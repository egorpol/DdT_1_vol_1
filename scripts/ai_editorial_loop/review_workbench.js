/* Interactive MEI Review Workbench (v3) client script.
 * Inlined into offline-ready HTML review dashboards by review_3pane.py.
 * Supports:
 *   - Bidirectional Verovio SVG hover/click <-> full MEI XML element highlighting
 *     <-> facsimile measure bounding-box highlighting (plus textarea caret jump)
 *   - mei-friend-style Facsimile Bounding-Box Editor (move, 8-handle resize,
 *     optional neighbor barline snap, draw new zone, delete/unlink, reassign @facs,
 *     undo/reset, synced between system strips and full-page facsimile view)
 *   - Live MEI XML editing, unified diffs, atomic validated JSON export/import
 */
(function () {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const XLINK_NS = 'http://www.w3.org/1999/xlink';

  const VALID_PREFS = {
    layout: new Set(['stacked', 'side']),
    scope: new Set(['both', 'system', 'measures']),
    raw: new Set(['hidden', 'shown']),
    code: new Set(['hidden', 'dsl', 'mei', 'both']),
    zoom: new Set(['s', 'm', 'l']),
    zones: new Set(['off', 'view', 'edit']),
  };

  const VALID_GRADES = new Set(['', 'pass', 'minor', 'major']);
  const VALID_ZONE_ACTIONS = new Set(['update', 'add', 'delete']);
  const VALID_XML_ID_RE = /^[A-Za-z_][\w.-]*$/;
  const AUDIO_MIN_SPEED = 0.25;
  const AUDIO_MAX_SPEED = 3.0;
  const VALID_AUDIO_SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 2, 3];
  const VALID_AUDIO_SPEED_SET = new Set(VALID_AUDIO_SPEEDS);
  const VALID_AUDIO_TIMBRES = new Set(['organ', 'harpsichord', 'piano']);
  const VALID_POSITION_SORT = new Set(['score', 'flagged']);
  const VALID_POSITION_RULER = new Set(['off', 'on']);

  const EVENT_TAGS = new Set([
    'syl', 'verse', 'dir', 'fing', 'tie', 'slur', 'fermata',
    'repeatMark', 'annot', 'accid', 'clef', 'dynam', 'tempo',
    'ornam', 'trill', 'mordent', 'turn', 'pedal',
  ]);

  const SYSTEM_CONTROL_CLASSES = new Set([
    'tie', 'slur', 'syl', 'dir', 'fermata', 'fing', 'repeatMark', 'dynam', 'tempo',
  ]);

  function hasOwn(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function isPlainObject(val) {
    return Boolean(val) && typeof val === 'object' && !Array.isArray(val);
  }

  function escHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function escAttr(s) {
    return escHtml(s).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function sanitizePrefs(rawPrefs, defaults) {
    const base = {
      layout: 'stacked',
      scope: 'both',
      raw: 'hidden',
      code: 'mei',
      zoom: 'm',
      zones: 'view',
    };
    const merged = {};
    for (const key of Object.keys(VALID_PREFS)) {
      const allowed = VALID_PREFS[key];
      const defVal = defaults && allowed.has(defaults[key]) ? defaults[key] : base[key];
      const userVal = rawPrefs && allowed.has(rawPrefs[key]) ? rawPrefs[key] : defVal;
      merged[key] = userVal;
    }
    return merged;
  }

  /* ---------- Offline Web Audio Playback Pure Helpers ---------- */
  function clampAudioSpeed(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 1;
    const clamped = Math.max(AUDIO_MIN_SPEED, Math.min(AUDIO_MAX_SPEED, n));
    return Math.round(clamped * 10000) / 10000;
  }

  function sanitizeAudioPrefs(raw, fallbackTimbre = 'organ') {
    const src = isPlainObject(raw) ? raw : {};
    const defaultTimbre = VALID_AUDIO_TIMBRES.has(fallbackTimbre) ? fallbackTimbre : 'organ';
    const rawSpeed = Number(src.speed);
    const speed = (Number.isFinite(rawSpeed) && rawSpeed >= AUDIO_MIN_SPEED && rawSpeed <= AUDIO_MAX_SPEED)
      ? Math.round(rawSpeed * 10000) / 10000
      : 1;
    const timbre = VALID_AUDIO_TIMBRES.has(src.timbre) ? src.timbre : defaultTimbre;
    const loop = Boolean(src.loop);
    return { speed, timbre, loop };
  }

  function sanitizePositionPrefs(raw, defaults = {}) {
    const src = isPlainObject(raw) ? raw : {};
    const defSort = VALID_POSITION_SORT.has(defaults.sort) ? defaults.sort : 'score';
    const defRuler = VALID_POSITION_RULER.has(defaults.ruler) ? defaults.ruler : 'off';
    const sort = VALID_POSITION_SORT.has(src.sort) ? src.sort : defSort;
    const ruler = VALID_POSITION_RULER.has(src.ruler) ? src.ruler : defRuler;
    return { sort, ruler };
  }

  function midiPitchToHz(midi) {
    return 440 * Math.pow(2, (Number(midi) - 69) / 12);
  }

  function parseAudioData(raw) {
    const empty = {
      hasAudio: false,
      baseBpm: 120,
      hasTempoChanges: false,
      defaultTimbre: 'organ',
      encodedInstrumentLabel: '',
      staves: [],
      measures: Object.create(null),
      systems: Object.create(null),
      notes: [],
    };
    if (!isPlainObject(raw)) return empty;

    const measures = Object.create(null);
    if (isPlainObject(raw.measures)) {
      for (const [mid, win] of Object.entries(raw.measures)) {
        if (Array.isArray(win) && win.length === 2) {
          const s = Number(win[0]);
          const e = Number(win[1]);
          if (Number.isFinite(s) && Number.isFinite(e) && e >= s) {
            measures[mid] = [s, e];
          }
        }
      }
    }

    const systems = Object.create(null);
    if (isPlainObject(raw.systems)) {
      for (const [sn, win] of Object.entries(raw.systems)) {
        if (Array.isArray(win) && win.length === 2) {
          const s = Number(win[0]);
          const e = Number(win[1]);
          if (Number.isFinite(s) && Number.isFinite(e) && e >= s) {
            systems[sn] = [s, e];
          }
        }
      }
    }

    const staves = [];
    if (Array.isArray(raw.staves)) {
      for (const st of raw.staves) {
        if (isPlainObject(st) && Number.isFinite(Number(st.n))) {
          const n = Math.round(Number(st.n));
          staves.push({ n, label: typeof st.label === 'string' && st.label ? st.label : ('Staff ' + n) });
        }
      }
    }

    const notes = [];
    if (Array.isArray(raw.notes)) {
      for (const row of raw.notes) {
        if (!Array.isArray(row) || row.length < 6) continue;
        const id = String(row[0] || '');
        const measureId = String(row[1] || '');
        const staff = Math.round(Number(row[2]));
        const timeMs = Number(row[3]);
        const durMs = Number(row[4]);
        const pitch = Math.round(Number(row[5]));
        const tiePrev = row.length >= 7 && row[6] ? String(row[6]) : '';
        if (!id || !measureId || !Number.isFinite(staff) || !Number.isFinite(timeMs) ||
            !Number.isFinite(durMs) || durMs <= 0 || !Number.isFinite(pitch) || pitch < 0 || pitch > 127) {
          continue;
        }
        notes.push({ id, measureId, staff, timeMs, durMs, pitch, tiePrev });
      }
    }
    notes.sort((a, b) => a.timeMs - b.timeMs || a.staff - b.staff || a.pitch - b.pitch || a.id.localeCompare(b.id));

    const rawBaseBpm = Number(raw.base_bpm);
    const baseBpm = Number.isFinite(rawBaseBpm) && rawBaseBpm > 0 ? rawBaseBpm : 120;
    const defaultTimbre = VALID_AUDIO_TIMBRES.has(raw.default_timbre) ? raw.default_timbre : 'organ';
    const encodedInstrumentLabel = typeof raw.encoded_instrument_label === 'string'
      ? raw.encoded_instrument_label
      : '';

    return {
      hasAudio: Boolean(raw.has_audio) && notes.length > 0,
      baseBpm,
      hasTempoChanges: Boolean(raw.has_tempo_changes),
      defaultTimbre,
      encodedInstrumentLabel,
      staves,
      measures,
      systems,
      notes,
    };
  }

  function buildPlaybackPlan(audioData, { kind, targetId, measureIds = null, mutedStaves = null } = {}) {
    if (!audioData || !kind || !targetId) return null;
    const targetKey = String(targetId);
    const isIterable = (v) => Boolean(v) && typeof v !== 'string' && typeof v[Symbol.iterator] === 'function';
    const muted = new Set(isIterable(mutedStaves) ? [...mutedStaves].map(Number) : []);

    let mList = [];
    if (kind === 'measure') {
      mList = [targetKey];
    } else if (kind === 'system') {
      if (isIterable(measureIds)) mList = [...measureIds];
      else if (hasOwn(audioData.systems, targetKey)) {
        const [sysStart, sysEnd] = audioData.systems[targetKey];
        for (const [mid, win] of Object.entries(audioData.measures)) {
          if (win[0] >= sysStart && win[1] <= sysEnd) mList.push(mid);
        }
      }
    } else {
      return null;
    }

    const mSet = new Set(mList);
    const measureSpansRaw = [];
    for (const mid of mList) {
      if (hasOwn(audioData.measures, mid)) {
        const [s, e] = audioData.measures[mid];
        measureSpansRaw.push({ id: mid, startMs: s, endMs: e });
      }
    }

    let winStartMs;
    let winEndMs;
    if (measureSpansRaw.length) {
      winStartMs = Math.min(...measureSpansRaw.map((m) => m.startMs));
      winEndMs = Math.max(...measureSpansRaw.map((m) => m.endMs));
    } else if (kind === 'system' && hasOwn(audioData.systems, targetKey)) {
      [winStartMs, winEndMs] = audioData.systems[targetKey];
    } else if (kind === 'measure' && hasOwn(audioData.measures, targetKey)) {
      [winStartMs, winEndMs] = audioData.measures[targetKey];
    } else {
      return null;
    }

    const selectedNotes = audioData.notes.filter((n) => mSet.has(n.measureId) && !muted.has(n.staff));
    const durationMs = Math.max(0, winEndMs - winStartMs);
    const measureSpans = measureSpansRaw
      .map((m) => ({
        id: m.id,
        startMs: Math.max(0, m.startMs - winStartMs),
        endMs: Math.max(0, m.endMs - winStartMs),
      }))
      .sort((a, b) => a.startMs - b.startMs);

    const visualEvents = [];
    const audioEvents = [];
    const includedById = new Map();
    const chainRootById = new Map();

    for (const n of selectedNotes) {
      const startMs = Math.max(0, n.timeMs - winStartMs);
      if (startMs >= durationMs) continue;
      const endMs = Math.min(durationMs, Math.max(startMs + 1, n.timeMs + n.durMs - winStartMs));
      visualEvents.push({
        id: n.id,
        measureId: n.measureId,
        staff: n.staff,
        startMs,
        endMs,
      });
      includedById.set(n.id, n);

      const prevNote = n.tiePrev ? includedById.get(n.tiePrev) : null;
      const rootAudio = prevNote ? chainRootById.get(prevNote.id) : null;
      if (prevNote && rootAudio && prevNote.pitch === n.pitch && prevNote.staff === n.staff) {
        // Tie continuation inside this playback window: sustain previous voice without re-striking.
        rootAudio.endMs = Math.max(rootAudio.endMs, endMs);
        chainRootById.set(n.id, rootAudio);
      } else {
        const ev = {
          id: n.id,
          measureId: n.measureId,
          staff: n.staff,
          pitch: n.pitch,
          startMs,
          endMs,
        };
        audioEvents.push(ev);
        chainRootById.set(n.id, ev);
      }
    }

    audioEvents.sort((a, b) => a.startMs - b.startMs || a.staff - b.staff || a.pitch - b.pitch);
    return {
      kind,
      targetId: targetKey,
      winStartMs,
      winEndMs,
      durationMs,
      measureSpans,
      visualEvents,
      audioEvents,
    };
  }

  function activePlaybackAtTime(plan, relMs) {
    const noteIds = new Set();
    let measureId = null;
    if (!plan || !Number.isFinite(relMs) || relMs < 0) {
      return { noteIds, measureId };
    }
    for (const ev of plan.visualEvents) {
      if (ev.startMs <= relMs && relMs < ev.endMs) {
        noteIds.add(ev.id);
        if (!measureId) measureId = ev.measureId;
      }
    }
    for (const span of plan.measureSpans || []) {
      if (span.startMs <= relMs && relMs < span.endMs) {
        measureId = span.id;
        break;
      }
    }
    return { noteIds, measureId };
  }

  function looksLikeGradeRecord(val) {
    if (!isPlainObject(val)) return false;
    if (hasOwn(val, 'grade') && typeof val.grade === 'string' && VALID_GRADES.has(val.grade)) {
      return !hasOwn(val, 'note') || typeof val.note === 'string';
    }
    return false;
  }

  function hasReviewActivity(snapshot) {
    if (!isPlainObject(snapshot)) return false;
    return ['grades', 'system_grades'].some((key) =>
      isPlainObject(snapshot[key]) && Object.values(snapshot[key]).some((rec) =>
        typeof rec === 'string' ? rec !== '' :
          (typeof rec?.grade === 'string' && rec.grade !== '') ||
          (typeof rec?.note === 'string' && rec.note.trim() !== '')
      )
    ) || ['measure_mei_edits', 'system_mei_edits', 'zone_edits', 'facs_links'].some((key) =>
      isPlainObject(snapshot[key]) && Object.keys(snapshot[key]).length > 0
    );
  }

  function reviewTimestamp(value) {
    return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)
      ? Date.parse(value) : NaN;
  }

  function shouldHydrateFromServer(localSnap, localSavedUtc, serverEntry, dirtySinceLoad) {
    if (dirtySinceLoad || !hasReviewActivity(serverEntry)) return false;
    const localMs = reviewTimestamp(localSavedUtc);
    const serverMs = reviewTimestamp(serverEntry.saved_utc);
    if (Number.isFinite(localMs) && Number.isFinite(serverMs)) {
      return serverMs > localMs;
    }
    return !hasReviewActivity(localSnap);
  }

  function makeDict(src) {
    const out = Object.create(null);
    if (src) {
      for (const [k, v] of Object.entries(src)) out[k] = v;
    }
    return out;
  }

  function cloneZoneEditsMap(src) {
    const out = Object.create(null);
    if (src) {
      for (const [k, v] of Object.entries(src)) out[k] = { ...v };
    }
    return out;
  }

  /* ---------- Facsimile Zone Geometry & Diff Helpers ---------- */
  function normalizeBounds(bounds) {
    if (!bounds || typeof bounds !== 'object') {
      return { hasBounds: false, minX: 0, minY: 0, maxX: Infinity, maxY: Infinity, width: Infinity, height: Infinity };
    }
    const hasFour =
      typeof bounds.ulx === 'number' && Number.isFinite(bounds.ulx) &&
      typeof bounds.uly === 'number' && Number.isFinite(bounds.uly) &&
      typeof bounds.lrx === 'number' && Number.isFinite(bounds.lrx) &&
      typeof bounds.lry === 'number' && Number.isFinite(bounds.lry) &&
      bounds.lrx > bounds.ulx && bounds.lry > bounds.uly;
    if (hasFour) {
      const minX = Math.round(bounds.ulx);
      const minY = Math.round(bounds.uly);
      const maxX = Math.round(bounds.lrx);
      const maxY = Math.round(bounds.lry);
      return { hasBounds: true, minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY };
    }
    const hasWH =
      typeof bounds.width === 'number' && Number.isFinite(bounds.width) && bounds.width > 0 &&
      typeof bounds.height === 'number' && Number.isFinite(bounds.height) && bounds.height > 0;
    if (hasWH) {
      const maxX = Math.round(bounds.width);
      const maxY = Math.round(bounds.height);
      return { hasBounds: true, minX: 0, minY: 0, maxX, maxY, width: maxX, height: maxY };
    }
    return { hasBounds: false, minX: 0, minY: 0, maxX: Infinity, maxY: Infinity, width: Infinity, height: Infinity };
  }

  function clampZoneRect(rect, bounds, minSize = 20) {
    const b = normalizeBounds(bounds);
    const effMinW = b.hasBounds ? Math.min(minSize, b.width) : minSize;
    const effMinH = b.hasBounds ? Math.min(minSize, b.height) : minSize;

    let ulx = Math.round(Number(rect.ulx) || 0);
    let uly = Math.round(Number(rect.uly) || 0);
    let lrx = Math.round(Number(rect.lrx) || 0);
    let lry = Math.round(Number(rect.lry) || 0);

    if (ulx > lrx) [ulx, lrx] = [lrx, ulx];
    if (uly > lry) [uly, lry] = [lry, uly];

    ulx = Math.max(b.minX, ulx);
    uly = Math.max(b.minY, uly);
    if (b.hasBounds) {
      ulx = Math.min(b.maxX - effMinW, ulx);
      uly = Math.min(b.maxY - effMinH, uly);
      lrx = Math.min(b.maxX, Math.max(ulx + effMinW, lrx));
      lry = Math.min(b.maxY, Math.max(uly + effMinH, lry));
    } else {
      lrx = Math.max(ulx + effMinW, lrx);
      lry = Math.max(uly + effMinH, lry);
    }
    return { ulx, uly, lrx, lry };
  }

  function applyZoneDrag(origRect, handle, dx, dy, bounds, minSize = 20) {
    const b = normalizeBounds(bounds);
    const effMinW = b.hasBounds ? Math.min(minSize, b.width) : minSize;
    const effMinH = b.hasBounds ? Math.min(minSize, b.height) : minSize;

    const rdx = Math.round(Number(dx) || 0);
    const rdy = Math.round(Number(dy) || 0);
    let { ulx, uly, lrx, lry } = origRect;

    if (handle === 'move') {
      const w = Math.max(effMinW, lrx - ulx);
      const h = Math.max(effMinH, lry - uly);
      let nx = ulx + rdx;
      let ny = uly + rdy;
      if (b.hasBounds) {
        nx = Math.max(b.minX, Math.min(b.maxX - w, nx));
        ny = Math.max(b.minY, Math.min(b.maxY - h, ny));
      } else {
        nx = Math.max(b.minX, nx);
        ny = Math.max(b.minY, ny);
      }
      return { ulx: Math.round(nx), uly: Math.round(ny), lrx: Math.round(nx + w), lry: Math.round(ny + h) };
    }

    if (handle.includes('w')) {
      ulx = Math.max(b.minX, Math.min(lrx - effMinW, ulx + rdx));
    }
    if (handle.includes('e')) {
      lrx = Math.min(b.maxX, Math.max(ulx + effMinW, lrx + rdx));
    }
    if (handle.includes('n')) {
      uly = Math.max(b.minY, Math.min(lry - effMinH, uly + rdy));
    }
    if (handle.includes('s')) {
      lry = Math.min(b.maxY, Math.max(uly + effMinH, lry + rdy));
    }
    return clampZoneRect({ ulx, uly, lrx, lry }, bounds, minSize);
  }

  function allocateCustomZoneId(pageTag, takenIds) {
    const cleanTag = String(pageTag || 'page')
      .replace(/[^A-Za-z0-9_-]+/g, '_')
      .replace(/^_+|_+$/g, '')
      .slice(0, 32) || 'page';
    let n = 1;
    let cand = 'zone_custom_' + cleanTag + '_' + n;
    while (takenIds && takenIds.has(cand)) {
      n++;
      cand = 'zone_custom_' + cleanTag + '_' + n;
    }
    return cand;
  }

  function hashMeiText(text) {
    let hash = 0x811c9dc5;
    for (let i = 0; i < text.length; i++) {
      hash = Math.imul(hash ^ text.charCodeAt(i), 0x01000193);
    }
    return (hash >>> 0).toString(16).padStart(8, '0');
  }

  const MEI_EDIT_KEYS = { measures: 'measure_mei_edits', systems: 'system_mei_edits' };
  const MAX_DWELL_INTERVAL_S = 60;
  const PRODUCTION_STORAGE_PREFIX = 'ddt-01-review-v2:';

  function accumulateDwellSeconds(prev, elapsedMs) {
    const add = Math.min(MAX_DWELL_INTERVAL_S, Math.max(0, Number(elapsedMs) / 1000));
    const base = Number(prev);
    const total = (Number.isFinite(base) ? base : 0) + (Number.isFinite(add) ? add : 0);
    return Math.round(total * 10) / 10;
  }

  function checkTargetStaleness(record, currentHash) {
    const rec = (record && typeof record === 'object') ? record : {};
    return Boolean(rec.target_sha256 && currentHash && rec.target_sha256 !== currentHash);
  }

  function evaluateNoteBlocking(record) {
    const rec = (typeof record === 'string') ? { grade: record, note: '' } : (record && typeof record === 'object' ? record : {});
    const note = typeof rec.note === 'string' ? rec.note : '';
    if (!note.trim()) return false;
    return !(rec.grade === 'pass' && rec.note_resolved === true);
  }

  function normalizeGradeRecord(record) {
    if (typeof record === 'string') return { grade: record, note: '' };
    if (!record || typeof record !== 'object') return { grade: '', note: '' };
    const out = { ...record };
    if (typeof out.grade !== 'string') out.grade = '';
    if (typeof out.note !== 'string') out.note = out.note == null ? '' : String(out.note);
    out.note_resolved = out.note_resolved === true && out.grade === 'pass';
    if (out.grade !== 'pass') out.note_resolved = false;
    return out;
  }

  function reconcileSavedState(saved, baseline) {
    const origZones = baseline?.origZones || Object.create(null);
    const origFacsLinks = baseline?.origFacsLinks || Object.create(null);
    const validBarIds = baseline?.validBarIds || null;
    const validSysIds = baseline?.validSysIds || null;

    const measureTargetHashes = baseline?.measureTargetHashes || baseline?.measure_target_hashes || null;
    const systemTargetHashes = baseline?.systemTargetHashes || baseline?.system_target_hashes || null;
    const savedMei = saved?.meta?.mei_sha256;
    const liveMei = baseline?.meiSha256 || baseline?.mei_sha256;
    const wholeMeiStale = Boolean(savedMei && liveMei && savedMei !== liveMei);
    const markWholeMeiStale = (rec) => {
      if (wholeMeiStale && rec && !rec.target_sha256 && (rec.grade || rec.note)) rec.stale = true;
    };
    const grades = Object.create(null);
    for (const [k, v] of Object.entries(saved.grades || {})) {
      const rec = normalizeGradeRecord(v);
      if (validBarIds && !validBarIds.has(k)) {
        rec.stale = true;
        rec.obsolete = true;
      } else if (measureTargetHashes && checkTargetStaleness(rec, measureTargetHashes[k])) {
        rec.stale = true;
      }
      markWholeMeiStale(rec);
      grades[k] = rec;
    }
    const system_grades = Object.create(null);
    for (const [k, v] of Object.entries(saved.system_grades || {})) {
      const rec = normalizeGradeRecord(v);
      if (validSysIds && !validSysIds.has(String(k))) {
        rec.stale = true;
        rec.obsolete = true;
      } else if (systemTargetHashes && checkTargetStaleness(rec, systemTargetHashes[String(k)])) {
        rec.stale = true;
      }
      markWholeMeiStale(rec);
      system_grades[k] = rec;
    }
    const meiState = {
      mei_edit_baselines: { measures: makeDict(), systems: makeDict() },
      stale_mei_edits: { measures: makeDict(), systems: makeDict() },
      legacy_mei_edit_targets: { measures: [], systems: [] },
      stale_legacy_mei_edit_targets: { measures: [], systems: [] },
    };
    for (const [kind, key] of Object.entries(MEI_EDIT_KEYS)) {
      const active = meiState[key] = makeDict();
      const validIds = kind === 'measures' ? validBarIds : validSysIds;
      const orig = baseline?.origMei?.[kind];
      const stale = meiState.stale_mei_edits[kind];
      const staleLegacy = new Set();
      for (const [id, text] of Object.entries(saved.stale_mei_edits?.[kind] || {})) {
        const origText = orig && hasOwn(orig, id) ? orig[id] : undefined;
        if ((!validIds || validIds.has(id)) && typeof text === 'string' && text !== origText) {
          stale[id] = text;
          if (saved.stale_legacy_mei_edit_targets?.[kind]?.includes(id)) staleLegacy.add(id);
        }
      }
      for (const [id, text] of Object.entries(saved[key] || {})) {
        const origText = orig && hasOwn(orig, id) ? orig[id] : undefined;
        if ((validIds && !validIds.has(id)) || text === origText) continue;
        const hash = orig && hashMeiText(origText ?? '');
        const savedHash = saved.mei_edit_baselines?.[kind]?.[id];
        const legacy = saved.legacy_mei_edit_targets?.[kind]?.includes(id);
        if (orig && typeof savedHash === 'string' && savedHash !== hash) {
          stale[id] = text;
          if (legacy) staleLegacy.add(id);
          else staleLegacy.delete(id);
        } else {
          active[id] = text;
          if (orig) meiState.mei_edit_baselines[kind][id] = hash;
          if (legacy) meiState.legacy_mei_edit_targets[kind].push(id);
        }
      }
      meiState.stale_legacy_mei_edit_targets[kind] = [...staleLegacy];
    }

    const zone_edits = Object.create(null);
    for (const [zid, ed] of Object.entries(saved.zone_edits || {})) {
      const existsNow = hasOwn(origZones, zid);
      if (ed.action === 'add') {
        if (!existsNow) {
          zone_edits[zid] = { ...ed };
        } else {
          const orig = origZones[zid];
          // If already applied with identical bounds, clear; if moved further, convert to update.
          if (orig.ulx !== ed.ulx || orig.uly !== ed.uly || orig.lrx !== ed.lrx || orig.lry !== ed.lry) {
            zone_edits[zid] = { action: 'update', ulx: ed.ulx, uly: ed.uly, lrx: ed.lrx, lry: ed.lry };
          }
        }
      } else if (ed.action === 'delete') {
        if (existsNow) zone_edits[zid] = { action: 'delete' };
      } else if (ed.action === 'update') {
        if (existsNow) {
          const orig = origZones[zid];
          if (orig.ulx !== ed.ulx || orig.uly !== ed.uly || orig.lrx !== ed.lrx || orig.lry !== ed.lry) {
            zone_edits[zid] = { ...ed };
          }
        }
      }
    }

    const facs_links = Object.create(null);
    for (const [mid, zid] of Object.entries(saved.facs_links || {})) {
      if (validBarIds && !validBarIds.has(mid)) continue;
      const origLink = hasOwn(origFacsLinks, mid) ? (origFacsLinks[mid] || '') : '';
      if (zid === origLink) continue;
      if (zid) {
        const isOrig = hasOwn(origZones, zid);
        const isAdded = hasOwn(zone_edits, zid) && zone_edits[zid].action === 'add';
        const isDeleted = hasOwn(zone_edits, zid) && zone_edits[zid].action === 'delete';
        if ((!isOrig && !isAdded) || isDeleted) continue;
      }
      facs_links[mid] = zid;
    }

    return { grades, system_grades, ...meiState, zone_edits, facs_links };
  }

  function computeNeighborSnap(activeZones, activeZoneId, handle, origRect, newRect, bounds, snapTol = 80, minSize = 20) {
    if (handle !== 'e' && handle !== 'w') return null;
    const active = activeZones.find((z) => z.zone_id === activeZoneId);
    if (!active) return null;
    const delta = handle === 'e' ? (newRect.lrx - origRect.lrx) : (newRect.ulx - origRect.ulx);
    if (delta === 0) return null;

    let best = null;
    let bestDist = Infinity;
    for (const cand of activeZones) {
      if (cand.zone_id === activeZoneId) continue;
      const sameSys = active.system && cand.system && active.system === cand.system;
      const overlapY = Math.min(origRect.lry, cand.lry) - Math.max(origRect.uly, cand.uly);
      const minH = Math.max(1, Math.min(origRect.lry - origRect.uly, cand.lry - cand.uly));
      if (!sameSys && overlapY / minH < 0.5) continue;

      const dist = handle === 'e'
        ? Math.abs(cand.ulx - origRect.lrx)
        : Math.abs(cand.lrx - origRect.ulx);
      if (dist <= snapTol && dist < bestDist) {
        bestDist = dist;
        best = cand;
      }
    }
    if (!best) return null;
    const nextRect = handle === 'e'
      ? applyZoneDrag(best, 'w', delta, 0, bounds, minSize)
      : applyZoneDrag(best, 'e', delta, 0, bounds, minSize);
    return { zone_id: best.zone_id, rect: nextRect };
  }

  function formatZoneXml(zone) {
    return (
      '<zone xml:id="' + escAttr(zone.zone_id) +
      '" type="measure" ulx="' + zone.ulx +
      '" uly="' + zone.uly +
      '" lrx="' + zone.lrx +
      '" lry="' + zone.lry + '"/>'
    );
  }

  function buildZoneDiffs(origZonesMap, zoneEdits, origFacsLinks, facsLinks) {
    const diffLines = [];
    const ids = new Set([
      ...Object.keys(origZonesMap || {}),
      ...Object.keys(zoneEdits || {}),
    ]);
    for (const zid of ids) {
      if (!hasOwn(zoneEdits, zid)) continue;
      const edit = zoneEdits[zid];
      const orig = hasOwn(origZonesMap, zid) ? origZonesMap[zid] : null;
      if (edit.action === 'delete' && orig) {
        diffLines.push('-' + formatZoneXml(orig));
      } else if (edit.action === 'add') {
        diffLines.push('+' + formatZoneXml({ zone_id: zid, ...edit }));
      } else if (edit.action === 'update' && orig) {
        const before = formatZoneXml(orig);
        const after = formatZoneXml({ zone_id: zid, ...edit });
        if (before !== after) {
          diffLines.push('-' + before);
          diffLines.push('+' + after);
        }
      }
    }
    for (const [mid, newZid] of Object.entries(facsLinks || {})) {
      const oldZid = hasOwn(origFacsLinks, mid) ? (origFacsLinks[mid] || '') : '';
      if (newZid !== oldZid) {
        diffLines.push(
          '-<measure xml:id="' + mid + '"' + (oldZid ? ' facs="#' + oldZid + '"' : '') + '>'
        );
        diffLines.push(
          '+<measure xml:id="' + mid + '"' + (newZid ? ' facs="#' + newZid + '"' : '') + '>'
        );
      }
    }
    return diffLines.join('\n');
  }

  /* ---------- Strict Import / Payload Validation ---------- */
  function validateGradeMap(raw, label, allowedKeys) {
    if (raw === undefined) return Object.create(null);
    if (!isPlainObject(raw)) {
      throw new Error(label + ' must be an object');
    }
    const out = Object.create(null);
    for (const [key, rec] of Object.entries(raw)) {
      if (allowedKeys && !allowedKeys.has(key)) {
        throw new Error(label + ' contains unknown key for this review: ' + key);
      }
      if (!isPlainObject(rec)) {
        throw new Error(label + '[' + key + '] must be an object');
      }
      const grade = rec.grade === undefined ? '' : rec.grade;
      const note = rec.note === undefined ? '' : rec.note;
      if (typeof grade !== 'string' || !VALID_GRADES.has(grade)) {
        throw new Error(label + '[' + key + '].grade is invalid');
      }
      if (typeof note !== 'string') {
        throw new Error(label + '[' + key + '].note must be a string');
      }
      if (Object.prototype.hasOwnProperty.call(rec, 'note_resolved') && typeof rec.note_resolved !== 'boolean') {
        throw new Error(label + '[' + key + '].note_resolved must be a boolean');
      }
      if (Object.prototype.hasOwnProperty.call(rec, 'seconds')) {
        if (typeof rec.seconds !== 'number' || !Number.isFinite(rec.seconds) || rec.seconds < 0) {
          throw new Error(label + '[' + key + '].seconds must be a finite number >= 0');
        }
      }
      if (Object.prototype.hasOwnProperty.call(rec, 'grading_method')
          && rec.grading_method !== 'manual' && rec.grading_method !== 'bulk_pass') {
        throw new Error(label + '[' + key + '].grading_method must be manual or bulk_pass');
      }
      out[key] = { ...rec, grade, note };
    }
    return out;
  }

  function validateXmlEditMap(raw, label, allowedKeys) {
    if (raw === undefined) return Object.create(null);
    if (!isPlainObject(raw)) {
      throw new Error(label + ' must be an object');
    }
    const out = Object.create(null);
    for (const [key, val] of Object.entries(raw)) {
      if (allowedKeys && !allowedKeys.has(key)) {
        throw new Error(label + ' contains unknown key for this review: ' + key);
      }
      if (typeof val !== 'string') {
        throw new Error(label + '[' + key + '] must be an XML string');
      }
      out[key] = val;
    }
    return out;
  }

  function validateZoneEditMap(raw, validZoneIds, surfaceBounds) {
    if (raw === undefined) return Object.create(null);
    if (!isPlainObject(raw)) {
      throw new Error('zone_edits must be an object');
    }
    const b = normalizeBounds(surfaceBounds);
    const out = Object.create(null);
    for (const [zid, rec] of Object.entries(raw)) {
      if (!VALID_XML_ID_RE.test(zid)) {
        throw new Error('zone_edits contains invalid xml:id: ' + zid);
      }
      if (!isPlainObject(rec)) {
        throw new Error('zone_edits[' + zid + '] must be an object');
      }
      const action = rec.action || 'update';
      if (typeof action !== 'string' || !VALID_ZONE_ACTIONS.has(action)) {
        throw new Error('zone_edits[' + zid + '].action is invalid');
      }
      if (validZoneIds) {
        if ((action === 'update' || action === 'delete') && !validZoneIds.has(zid)) {
          throw new Error('zone_edits contains unknown zone for this review: ' + zid);
        }
        if (action === 'add' && validZoneIds.has(zid)) {
          throw new Error('zone_edits[' + zid + '] cannot add an already-existing zone id');
        }
      }
      if (action === 'delete') {
        out[zid] = { action: 'delete' };
        continue;
      }
      const rawCoords = ['ulx', 'uly', 'lrx', 'lry'].map((k) => rec[k]);
      if (rawCoords.some((n) => typeof n !== 'number' || !Number.isFinite(n))) {
        throw new Error('zone_edits[' + zid + '] requires finite JSON number ulx/uly/lrx/lry');
      }
      const [ulx, uly, lrx, lry] = rawCoords.map((n) => Math.round(n));
      if (ulx >= lrx || uly >= lry || (!b.hasBounds && (ulx < 0 || uly < 0))) {
        throw new Error('zone_edits[' + zid + '] has invalid box bounds');
      }
      if (b.hasBounds && (ulx < b.minX || uly < b.minY || lrx > b.maxX || lry > b.maxY)) {
        throw new Error('zone_edits[' + zid + '] exceeds surface bounds');
      }
      const entry = { action, ulx, uly, lrx, lry };
      if (rec.system !== undefined && typeof rec.system === 'number' && Number.isInteger(rec.system)) {
        entry.system = rec.system;
      }
      out[zid] = entry;
    }
    return out;
  }

  function validateFacsLinkMap(raw, validBarIds, validZoneIds, zoneEdits) {
    if (raw === undefined) return Object.create(null);
    if (!isPlainObject(raw)) {
      throw new Error('facs_links must be an object');
    }
    const out = Object.create(null);
    for (const [mid, val] of Object.entries(raw)) {
      if (validBarIds && !validBarIds.has(mid)) {
        throw new Error('facs_links contains unknown measure key: ' + mid);
      }
      if (typeof val !== 'string') {
        throw new Error('facs_links[' + mid + '] must be a zone id string');
      }
      const zid = val.startsWith('#') ? val.slice(1) : val;
      if (zid) {
        if (!VALID_XML_ID_RE.test(zid)) {
          throw new Error('facs_links[' + mid + '] has invalid zone id: ' + zid);
        }
        if (validZoneIds) {
          const isAdded = hasOwn(zoneEdits, zid) && zoneEdits[zid].action === 'add';
          const isDeleted = hasOwn(zoneEdits, zid) && zoneEdits[zid].action === 'delete';
          if ((!validZoneIds.has(zid) && !isAdded) || isDeleted) {
            throw new Error('facs_links[' + mid + '] references unavailable zone: ' + zid);
          }
        }
      }
      out[mid] = zid;
    }
    return out;
  }

  function parseImportPayload(data, expectedContext) {
    if (!isPlainObject(data)) {
      throw new Error('Review JSON must be an object');
    }
    if (Object.keys(data).length === 0) {
      throw new Error('Review JSON is empty. Use an explicit container such as {"grades":{}} to clear a review.');
    }
    const expectedStem = expectedContext?.bsb_stem || '';
    const expectedUnit = expectedContext?.unit_id || '';
    const validBarIds = expectedContext?.validBarIds || null;
    const validSysIds = expectedContext?.validSysIds || null;
    const validZoneIds = expectedContext?.validZoneIds || null;
    const surfaceBounds = expectedContext?.surfaceBounds || null;

    const containerKeys = [
      'grades', 'system_grades', 'measure_mei_edits', 'system_mei_edits',
      'zone_edits', 'facs_links',
    ];
    const hasContainerKey = containerKeys.some((k) => hasOwn(data, k));
    const entries = Object.entries(data);
    const allBareRecords = entries.length > 0 && entries.every(([, v]) => looksLikeGradeRecord(v));

    if (!hasContainerKey || allBareRecords) {
      return {
        grades: validateGradeMap(data, 'grades', validBarIds),
        system_grades: Object.create(null),
        measure_mei_edits: Object.create(null),
        system_mei_edits: Object.create(null),
        zone_edits: Object.create(null),
        facs_links: Object.create(null),
      };
    }
    if (expectedStem && isPlainObject(data.meta) && typeof data.meta.bsb_stem === 'string' && data.meta.bsb_stem && data.meta.bsb_stem !== expectedStem) {
      throw new Error('Review JSON belongs to ' + data.meta.bsb_stem + ', not ' + expectedStem);
    }
    if (expectedUnit && isPlainObject(data.meta) && typeof data.meta.unit_id === 'string' && data.meta.unit_id && data.meta.unit_id !== expectedUnit) {
      throw new Error('Review JSON belongs to unit ' + data.meta.unit_id + ', not ' + expectedUnit);
    }
    const expectedPrefix = expectedContext?.storage_prefix || '';
    if (expectedPrefix) {
      const payloadPrefix = (typeof data.storage_prefix === 'string' && data.storage_prefix)
        || (isPlainObject(data.meta) && typeof data.meta.storage_prefix === 'string' ? data.meta.storage_prefix : '');
      if (payloadPrefix && payloadPrefix !== expectedPrefix) {
        throw new Error('Review JSON storage_prefix ' + payloadPrefix + ' does not match ' + expectedPrefix);
      }
      const payloadKey = typeof data.storage_key === 'string' ? data.storage_key : '';
      if (payloadKey && !payloadKey.startsWith(expectedPrefix)) {
        throw new Error('Review JSON storage_key is outside ' + expectedPrefix);
      }
    }
    const zone_edits = validateZoneEditMap(data.zone_edits, validZoneIds, surfaceBounds);
    const facs_links = validateFacsLinkMap(data.facs_links, validBarIds, validZoneIds, zone_edits);
    const measure_mei_edits = validateXmlEditMap(data.measure_mei_edits, 'measure_mei_edits', validBarIds);
    const system_mei_edits = validateXmlEditMap(data.system_mei_edits, 'system_mei_edits', validSysIds);
    const legacy = !(isPlainObject(data.meta) && Number(data.meta.workbench_version) >= 3);
    const targets = data.legacy_mei_edit_targets;
    if (hasOwn(data, 'legacy_mei_edit_targets') &&
        (!isPlainObject(targets) || Object.keys(targets).some((kind) => !hasOwn(MEI_EDIT_KEYS, kind)))) {
      throw new Error('legacy_mei_edit_targets must contain systems and/or measures');
    }
    const legacy_mei_edit_targets = { systems: [], measures: [] };
    for (const [kind, edits] of Object.entries({ systems: system_mei_edits, measures: measure_mei_edits })) {
      const ids = targets && hasOwn(targets, kind) ? targets[kind] : [];
      if (!Array.isArray(ids) || !ids.every((id) => typeof id === 'string' && hasOwn(edits, id))) {
        throw new Error('legacy_mei_edit_targets.' + kind + ' must list imported XML edit IDs');
      }
      legacy_mei_edit_targets[kind] = legacy ? Object.keys(edits) : [...new Set(ids)];
    }
    return {
      grades: validateGradeMap(data.grades, 'grades', expectedContext?.allowObsoleteGrades ? null : validBarIds),
      system_grades: validateGradeMap(data.system_grades, 'system_grades', expectedContext?.allowObsoleteGrades ? null : validSysIds),
      measure_mei_edits,
      system_mei_edits,
      zone_edits,
      facs_links,
      ...(legacy_mei_edit_targets.systems.length || legacy_mei_edit_targets.measures.length ? { legacy_mei_edit_targets } : {}),
    };
  }

  /* ---------- High-Signal, Full-Element MEI XML Syntax Highlighter & ID Cross-Linker ---------- */
  function highlightAttrs(attrsRaw) {
    const attrRe = /([A-Za-z_][\w:.-]*)(\s*=\s*)(?:"([^"]*)"|'([^']*)')/g;
    let res = '';
    let last = 0;
    let xmlId = '';
    let am;
    while ((am = attrRe.exec(attrsRaw)) !== null) {
      res += escHtml(attrsRaw.slice(last, am.index));
      last = attrRe.lastIndex;
      const [, aName, eq, dVal, sVal] = am;
      const quote = dVal !== undefined ? '"' : "'";
      const rawVal = dVal !== undefined ? dVal : sVal;
      const safeVal = escHtml(rawVal);
      if (aName === 'xml:id' && rawVal) {
        xmlId = rawVal;
        res +=
          '<span class="x-attr-align">xml:id</span>' +
          escHtml(eq) +
          quote +
          '<span class="mei-id-ref" data-ref="' + escAttr(rawVal) + '">' + safeVal + '</span>' +
          quote;
      } else if (aName === 'startid' || aName === 'endid' || aName === 'plist' || aName === 'facs') {
        const linked = rawVal.split(/(\s+)/).map((part) => {
          if (part.startsWith('#') && part.length > 1) {
            const id = part.slice(1);
            return '<span class="mei-id-ref" data-ref="' + escAttr(id) + '">' + escHtml(part) + '</span>';
          }
          return escHtml(part);
        }).join('');
        res += '<span class="x-attr-align">' + escHtml(aName) + '</span>' + escHtml(eq) + quote + linked + quote;
      } else {
        res += escHtml(aName) + escHtml(eq) + quote + safeVal + quote;
      }
    }
    res += escHtml(attrsRaw.slice(last));
    return { html: res, xmlId };
  }

  function highlightMeiXml(xml) {
    if (!xml) return '<span class="muted">(No MEI XML)</span>';
    // Highlight event/text tags, text nodes, interactive xml:id/#ref/facs links,
    // and wrap every element carrying xml:id in `<span class="x-el" data-mei-id="...">`.
    const tokenRe = /(<!--[\s\S]*?(?:-->|$)|<\/?[A-Za-z_][\w:.-]*(?:\s+(?:"[^"]*"|'[^']*'|[^<>"'])*)?\/?>|[^<]+|<)/g;
    const stack = [];
    let out = '';
    let m;
    while ((m = tokenRe.exec(xml)) !== null) {
      const tok = m[0];
      if (tok.startsWith('<!--')) {
        out += '<span class="x-cmt">' + escHtml(tok) + '</span>';
      } else if (tok.startsWith('<')) {
        const tagMatch = /^<(\/?)([A-Za-z_][\w:.-]*)([\s\S]*?)(\/?)>$/.exec(tok);
        if (!tagMatch) {
          out += escHtml(tok);
          continue;
        }
        const [, slash, name, attrsRaw, selfClose] = tagMatch;
        const isEv = EVENT_TAGS.has(name);
        const { html: attrsHtml, xmlId } = slash ? { html: escHtml(attrsRaw), xmlId: '' } : highlightAttrs(attrsRaw);
        const renderedTag = isEv
          ? '<span class="x-tag-ev">&lt;' + slash + escHtml(name) + '</span>' +
            attrsHtml +
            '<span class="x-tag-ev">' + selfClose + '&gt;</span>'
          : '&lt;' + slash + escHtml(name) + attrsHtml + selfClose + '&gt;';

        if (slash) {
          out += renderedTag;
          let matchIdx = -1;
          for (let i = stack.length - 1; i >= 0; i--) {
            if (stack[i].name === name) {
              matchIdx = i;
              break;
            }
          }
          if (matchIdx !== -1) {
            while (stack.length > matchIdx) {
              const popped = stack.pop();
              if (popped.hasWrapper) out += '</span>';
            }
          }
        } else if (selfClose) {
          if (xmlId) {
            out += '<span class="x-el" data-mei-id="' + escAttr(xmlId) + '">' + renderedTag + '</span>';
          } else {
            out += renderedTag;
          }
        } else {
          if (xmlId) {
            out += '<span class="x-el" data-mei-id="' + escAttr(xmlId) + '">' + renderedTag;
            stack.push({ name, hasWrapper: true });
          } else {
            out += renderedTag;
            stack.push({ name, hasWrapper: false });
          }
        }
      } else if (tok.trim()) {
        out += '<span class="x-txt">' + escHtml(tok) + '</span>';
      } else {
        out += escHtml(tok);
      }
    }
    while (stack.length) {
      const popped = stack.pop();
      if (popped.hasWrapper) out += '</span>';
    }
    return out;
  }

  function validateMeiFragment(xmlText, parserCtor) {
    const text = String(xmlText || '');
    if (!text.trim()) {
      return { ok: false, error: 'Empty MEI fragment' };
    }
    const Parser = parserCtor || (typeof DOMParser !== 'undefined' ? DOMParser : null);
    if (!Parser) {
      return { ok: true, error: '' };
    }
    try {
      const wrapped = '<section xmlns="http://www.music-encoding.org/ns/mei">' + text + '</section>';
      const doc = new Parser().parseFromString(wrapped, 'application/xml');
      const err = doc && typeof doc.querySelector === 'function' ? doc.querySelector('parsererror') : null;
      if (err) {
        const msg = (err.textContent || 'Malformed XML').replace(/\s+/g, ' ').trim();
        return { ok: false, error: msg.slice(0, 120) };
      }
      return { ok: true, error: '' };
    } catch (e) {
      return { ok: false, error: String(e) };
    }
  }

  /* ---------- Standard Multi-Hunk Unified Line Diff for Export ---------- */
  function splitLinesWithEol(text) {
    if (!text) return { lines: [], hasTrailingNewline: true };
    const hasTrailingNewline = text.endsWith('\n');
    const body = hasTrailingNewline ? text.slice(0, -1) : text;
    return { lines: body.split('\n'), hasTrailingNewline };
  }

  function buildUnifiedDiff(origText, editedText, maxLines = 40, contextLines = 1) {
    const rawA = origText || '';
    const rawB = editedText || '';
    if (rawA === rawB) return '';

    const splitA = splitLinesWithEol(rawA);
    const splitB = splitLinesWithEol(rawB);
    const a = splitA.lines;
    const b = splitB.lines;
    const noNlMarker = '\\ No newline at end of file';
    const aLastNoNl = a.length > 0 && !splitA.hasTrailingNewline;
    const bLastNoNl = b.length > 0 && !splitB.hasTrailingNewline;
    const onlyEolChanged =
      a.length === b.length &&
      a.every((line, idx) => line === b[idx]) &&
      splitA.hasTrailingNewline !== splitB.hasTrailingNewline;

    const hunks = [];

    if (onlyEolChanged && a.length > 0) {
      const lastIdx = a.length - 1;
      const startIdx = Math.max(0, lastIdx - contextLines);
      const count = lastIdx - startIdx + 1;
      const hLines = ['@@ -' + (startIdx + 1) + ',' + count + ' +' + (startIdx + 1) + ',' + count + ' @@'];
      for (let k = startIdx; k < lastIdx; k++) hLines.push(' ' + a[k]);
      hLines.push('-' + a[lastIdx]);
      if (aLastNoNl) hLines.push(noNlMarker);
      hLines.push('+' + b[lastIdx]);
      if (bLastNoNl) hLines.push(noNlMarker);
      hunks.push(hLines);
    } else {
      let prefix = 0;
      while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) prefix++;
      let endA = a.length - 1;
      let endB = b.length - 1;
      while (endA >= prefix && endB >= prefix && a[endA] === b[endB]) {
        endA--;
        endB--;
      }
      if (aLastNoNl !== bLastNoNl && endA < a.length - 1 && endB < b.length - 1) {
        endA = a.length - 1;
        endB = b.length - 1;
      }

      const midA = a.slice(prefix, endA + 1);
      const midB = b.slice(prefix, endB + 1);

      if (midA.length * midB.length <= 200000) {
        const m = midA.length;
        const n = midB.length;
        const stride = n + 1;
        const dp = new Int32Array((m + 1) * stride);
        for (let i = m - 1; i >= 0; i--) {
          const row = i * stride;
          const nextRow = (i + 1) * stride;
          for (let j = n - 1; j >= 0; j--) {
            if (midA[i] === midB[j]) {
              dp[row + j] = dp[nextRow + j + 1] + 1;
            } else {
              const down = dp[nextRow + j];
              const right = dp[row + j + 1];
              dp[row + j] = down >= right ? down : right;
            }
          }
        }

        const ops = [];
        for (let k = Math.max(0, prefix - contextLines); k < prefix; k++) {
          ops.push({ kind: ' ', text: a[k], aLine: k + 1, bLine: k + 1 });
        }
        let i = 0;
        let j = 0;
        while (i < m && j < n) {
          if (midA[i] === midB[j] && !(i === m - 1 && j === n - 1 && endA === a.length - 1 && endB === b.length - 1 && aLastNoNl !== bLastNoNl)) {
            ops.push({ kind: ' ', text: midA[i], aLine: prefix + i + 1, bLine: prefix + j + 1 });
            i++;
            j++;
          } else if (i === m - 1 && j === n - 1 && midA[i] === midB[j] && aLastNoNl !== bLastNoNl) {
            ops.push({ kind: '-', text: midA[i], aLine: prefix + i + 1, bLine: prefix + j + 1 });
            ops.push({ kind: '+', text: midB[j], aLine: prefix + i + 1, bLine: prefix + j + 1 });
            i++;
            j++;
          } else if (dp[(i + 1) * stride + j] >= dp[i * stride + j + 1]) {
            ops.push({ kind: '-', text: midA[i], aLine: prefix + i + 1, bLine: prefix + j + 1 });
            i++;
          } else {
            ops.push({ kind: '+', text: midB[j], aLine: prefix + i + 1, bLine: prefix + j + 1 });
            j++;
          }
        }
        while (i < m) {
          ops.push({ kind: '-', text: midA[i], aLine: prefix + i + 1, bLine: prefix + j + 1 });
          i++;
        }
        while (j < n) {
          ops.push({ kind: '+', text: midB[j], aLine: prefix + i + 1, bLine: prefix + j + 1 });
          j++;
        }
        for (let k = 0; k < contextLines && endA + 1 + k < a.length; k++) {
          ops.push({ kind: ' ', text: a[endA + 1 + k], aLine: endA + 2 + k, bLine: endB + 2 + k });
        }

        const changeIdxs = [];
        for (let idx = 0; idx < ops.length; idx++) {
          if (ops[idx].kind !== ' ') changeIdxs.push(idx);
        }

        let c = 0;
        while (c < changeIdxs.length) {
          const hStart = Math.max(0, changeIdxs[c] - contextLines);
          let hEnd = Math.min(ops.length - 1, changeIdxs[c] + contextLines);
          while (c + 1 < changeIdxs.length && changeIdxs[c + 1] - contextLines <= hEnd + 1) {
            c++;
            hEnd = Math.min(ops.length - 1, changeIdxs[c] + contextLines);
          }
          const slice = ops.slice(hStart, hEnd + 1);
          const aCount = slice.filter((op) => op.kind !== '+').length;
          const bCount = slice.filter((op) => op.kind !== '-').length;
          const firstA = slice.find((op) => op.kind !== '+');
          const firstB = slice.find((op) => op.kind !== '-');
          const aStart = aCount === 0 ? Math.max(0, slice[0].aLine - 1) : firstA.aLine;
          const bStart = bCount === 0 ? Math.max(0, slice[0].bLine - 1) : firstB.bLine;
          const hLines = ['@@ -' + aStart + ',' + aCount + ' +' + bStart + ',' + bCount + ' @@'];
          for (const op of slice) {
            hLines.push(op.kind + op.text);
            if (op.kind === '-' && aLastNoNl && op.aLine === a.length) hLines.push(noNlMarker);
            if (op.kind === '+' && bLastNoNl && op.bLine === b.length) hLines.push(noNlMarker);
            if (op.kind === ' ' && aLastNoNl && bLastNoNl && op.aLine === a.length && op.bLine === b.length) {
              hLines.push(noNlMarker);
            }
          }
          hunks.push(hLines);
          c++;
        }
      } else {
        const preCtx = prefix > 0 ? Math.min(contextLines, prefix) : 0;
        const postCtx = endA + 1 < a.length ? Math.min(contextLines, a.length - (endA + 1)) : 0;
        const aCount = preCtx + (endA - prefix + 1) + postCtx;
        const bCount = preCtx + (endB - prefix + 1) + postCtx;
        const aStart = aCount === 0 ? prefix : (prefix - preCtx + 1);
        const bStart = bCount === 0 ? prefix : (prefix - preCtx + 1);
        const hLines = ['@@ -' + aStart + ',' + aCount + ' +' + bStart + ',' + bCount + ' @@'];
        for (let k = prefix - preCtx; k < prefix; k++) hLines.push(' ' + a[k]);
        for (let k = prefix; k <= endA; k++) {
          hLines.push('-' + a[k]);
          if (aLastNoNl && k === a.length - 1) hLines.push(noNlMarker);
        }
        for (let k = prefix; k <= endB; k++) {
          hLines.push('+' + b[k]);
          if (bLastNoNl && k === b.length - 1) hLines.push(noNlMarker);
        }
        for (let k = 0; k < postCtx; k++) hLines.push(' ' + a[endA + 1 + k]);
        hunks.push(hLines);
      }
    }

    const totalLines = hunks.reduce((sum, h) => sum + h.length, 0);
    if (totalLines <= maxLines) {
      return hunks.map((h) => h.join('\n')).join('\n');
    }
    const kept = [];
    let used = 0;
    let omittedHunks = 0;
    for (const h of hunks) {
      if (kept.length > 0 && used + h.length > maxLines) {
        omittedHunks++;
      } else {
        kept.push(h);
        used += h.length;
      }
    }
    if (omittedHunks > 0) {
      return (
        kept.map((h) => h.join('\n')).join('\n') +
        '\n# ... (' + omittedHunks + ' more hunk(s) omitted; use JSON export for full XML)'
      );
    }
    const flat = kept[0];
    return (
      flat.slice(0, maxLines).join('\n') +
      '\n# ... (' + (flat.length - maxLines) + ' more lines; use JSON export for full XML)'
    );
  }

  function cssEscape(val) {
    if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
      return CSS.escape(val);
    }
    return String(val).replace(/([^\w-])/g, '\\$1');
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'xlink:href') el.setAttributeNS(XLINK_NS, 'xlink:href', String(v));
        else el.setAttribute(k, String(v));
      }
    }
    return el;
  }

  function initWorkbench() {
    if (typeof document === 'undefined' || !document.body) return;
    const META = globalThis.__REVIEW_META__;
    let rawOrigMei = globalThis.__REVIEW_ORIG_MEI__;
    if (!rawOrigMei) {
      const dataEl = document.getElementById('review-orig-mei-data');
      if (dataEl && dataEl.textContent) {
        try { rawOrigMei = JSON.parse(dataEl.textContent); } catch {}
      }
    }
    if (!META || !rawOrigMei) return;
    const ORIG_MEI = {
      systems: makeDict(rawOrigMei.systems),
      measures: makeDict(rawOrigMei.measures),
    };

    let rawFacs = globalThis.__REVIEW_FACS_DATA__;
    if (!rawFacs) {
      const facsEl = document.getElementById('review-facs-data');
      if (facsEl && facsEl.textContent) {
        try { rawFacs = JSON.parse(facsEl.textContent); } catch {}
      }
    }
    const hasRawFacs = isPlainObject(rawFacs);

    let rawAudio = globalThis.__REVIEW_AUDIO_DATA__;
    if (!rawAudio) {
      const audioEl = document.getElementById('review-audio-data');
      if (audioEl && audioEl.textContent) {
        try { rawAudio = JSON.parse(audioEl.textContent); } catch {}
      }
    }
    const AUDIO_DATA = parseAudioData(rawAudio);
    const FACS_DATA = hasRawFacs ? rawFacs : {
      surface_id: '',
      has_facsimile: false,
      surface_bounds: { ulx: 0, uly: 0, lrx: 0, lry: 0 },
      width: 0,
      height: 0,
      page_image: '',
      system_crops: {},
      zones: [],
      measures: [],
      existing_mei_ids: [],
    };
    const sbRaw = isPlainObject(FACS_DATA.surface_bounds) ? FACS_DATA.surface_bounds : null;
    const SURFACE_BOUNDS = sbRaw && Number(sbRaw.lrx) > Number(sbRaw.ulx) && Number(sbRaw.lry) > Number(sbRaw.uly)
      ? {
          ulx: Number(sbRaw.ulx),
          uly: Number(sbRaw.uly),
          lrx: Number(sbRaw.lrx),
          lry: Number(sbRaw.lry),
          width: Number(sbRaw.lrx) - Number(sbRaw.ulx),
          height: Number(sbRaw.lry) - Number(sbRaw.uly),
        }
      : {
          ulx: 0,
          uly: 0,
          lrx: Number(FACS_DATA.width) || 0,
          lry: Number(FACS_DATA.height) || 0,
          width: Number(FACS_DATA.width) || 0,
          height: Number(FACS_DATA.height) || 0,
        };
    const EXISTING_MEI_IDS = new Set(Array.isArray(FACS_DATA.existing_mei_ids) ? FACS_DATA.existing_mei_ids : []);
    const ORIG_ZONES = Object.create(null);
    const ORIG_FACS_LINKS = Object.create(null);
    const MEASURE_INFO = Object.create(null);
    for (const z of (FACS_DATA.zones || [])) {
      if (z && z.zone_id) ORIG_ZONES[z.zone_id] = { ...z };
    }
    for (const m of (FACS_DATA.measures || [])) {
      if (m && m.measure_id) {
        MEASURE_INFO[m.measure_id] = { ...m };
        ORIG_FACS_LINKS[m.measure_id] = m.facs_zone_id || '';
      }
    }
    for (const card of document.querySelectorAll('.bar-card')) {
      const mid = card.dataset.barId;
      if (mid && !hasOwn(MEASURE_INFO, mid)) {
        MEASURE_INFO[mid] = {
          measure_id: mid,
          measure_n: card.dataset.measureN || '',
          system: Number(card.dataset.system) || 0,
          facs_zone_id: '',
        };
      }
    }

    const posRawEl = document.getElementById('review-position-data');
    let rawPosData = {};
    try {
      rawPosData = posRawEl ? JSON.parse(posRawEl.textContent || '{}') : {};
    } catch {
      rawPosData = {};
    }
    const POS_DATA = {
      measures: isPlainObject(rawPosData?.measures) ? rawPosData.measures : {},
      rulersBySystem: isPlainObject(rawPosData?.rulers_by_system) ? rawPosData.rulers_by_system : {},
      flaggedCount: Number(rawPosData?.flagged_measure_count) || 0,
    };
    POS_DATA.hasFlags = POS_DATA.flaggedCount > 0 ||
      Object.values(POS_DATA.measures).some((m) => Boolean(m?.flagged));
    POS_DATA.hasRulers = Object.keys(POS_DATA.rulersBySystem).length > 0;
    const defaultPosPrefs = {
      sort: POS_DATA.hasFlags ? 'flagged' : 'score',
      ruler: POS_DATA.hasRulers ? 'on' : 'off',
    };
    let positionPrefs = sanitizePositionPrefs(null, defaultPosPrefs);

    const validBarIds = new Set([...document.querySelectorAll('.bar-card')].map((c) => c.dataset.barId));
    const validSysIds = new Set([...document.querySelectorAll('.system-block')].map((s) => s.dataset.system));
    const validZoneIds = new Set(Object.keys(ORIG_ZONES));
    const importContext = {
      bsb_stem: META.bsb_stem,
      unit_id: META.unit_id || '',
      validBarIds,
      validSysIds,
      validZoneIds: (hasRawFacs || validZoneIds.size > 0) ? validZoneIds : null,
      surfaceBounds: SURFACE_BOUNDS.width > 0 && SURFACE_BOUNDS.height > 0 ? SURFACE_BOUNDS : null,
      storage_prefix: (typeof META.storage_prefix === 'string' && META.storage_prefix)
        ? META.storage_prefix : PRODUCTION_STORAGE_PREFIX,
    };

    const UNIT_SEG = META.unit_id ? (META.unit_id + ':') : '';
    const STORAGE_PREFIX = (typeof META.storage_prefix === 'string' && META.storage_prefix)
      ? META.storage_prefix : PRODUCTION_STORAGE_PREFIX;
    const API_PATH = (typeof META.api_path === 'string' && META.api_path) ? META.api_path : '/api/review-state';
    const STATE_KEY = STORAGE_PREFIX + META.bsb_stem + ':' + UNIT_SEG + META.review_id;
    const FALLBACK_V2_STATE_KEY = STORAGE_PREFIX + META.bsb_stem + ':' + META.review_id;
    const LEGACY_STATE_KEY = 'ddt-01-3pane-review:' + META.bsb_stem + ':' + META.review_id;
    const PREFS_KEY = STORAGE_PREFIX === PRODUCTION_STORAGE_PREFIX
      ? 'ddt-01-review-v2-prefs'
      : (STORAGE_PREFIX + 'prefs');
    const ALLOW_LEGACY_KEYS = STORAGE_PREFIX === PRODUCTION_STORAGE_PREFIX;

    function apiUrl(extraQuery) {
      if (!extraQuery) return API_PATH;
      return API_PATH.includes('?') ? (API_PATH + '&' + extraQuery) : (API_PATH + '?' + extraQuery);
    }

    const baseline = {
      origZones: ORIG_ZONES,
      origFacsLinks: ORIG_FACS_LINKS,
      origMei: ORIG_MEI,
      validBarIds,
      validSysIds,
      measureTargetHashes: META.measure_target_hashes || {},
      systemTargetHashes: META.system_target_hashes || {},
      meiSha256: META.mei_sha256 || '',
    };
    const state = reconcileSavedState({});
    let localSavedUtc;
    try {
      const rawSaved = localStorage.getItem(STATE_KEY)
        || (ALLOW_LEGACY_KEYS && UNIT_SEG ? localStorage.getItem(FALLBACK_V2_STATE_KEY) : null);
      if (rawSaved) {
        const saved = JSON.parse(rawSaved);
        localSavedUtc = saved?.saved_utc;
        // Local v2 and v3 snapshots shared a storage key and did not declare a version.
        // Only file imports with known legacy provenance acquire new legacy markers.
        const parsedSaved = parseImportPayload(saved?.measure_mei_edits || saved?.system_mei_edits
          ? { ...saved, meta: { workbench_version: 3 } } : saved);
        const reconciled = reconcileSavedState({ ...saved, ...parsedSaved }, baseline);
        Object.assign(state, reconciled);
        if (isPlainObject(saved.meta)) state.saved_meta = { ...saved.meta };
      } else if (ALLOW_LEGACY_KEYS) {
        const legacySaved = localStorage.getItem(LEGACY_STATE_KEY);
        if (legacySaved) {
          state.grades = parseImportPayload(JSON.parse(legacySaved)).grades;
        }
      }
    } catch {}

    const userPrefs = {};
    const templateScope = sanitizePrefs(null, META.defaults).scope;
    const scopeByDefault = {};
    const defaultAudioTimbre = AUDIO_DATA.defaultTimbre || 'organ';
    let userSelectedTimbre = null;
    let audioBarOpen = true;
    let audioPrefs = sanitizeAudioPrefs(null, defaultAudioTimbre);
    try {
      const savedPrefs = JSON.parse(localStorage.getItem(PREFS_KEY) || 'null');
      if (isPlainObject(savedPrefs)) {
        for (const key of Object.keys(VALID_PREFS)) {
          if (key !== 'scope' && !(key === 'zones' && savedPrefs[key] === 'edit') &&
              VALID_PREFS[key].has(savedPrefs[key])) {
            userPrefs[key] = savedPrefs[key];
          }
        }
        for (const scope of VALID_PREFS.scope) {
          const value = savedPrefs.scope_by_default?.[scope];
          if (VALID_PREFS.scope.has(value)) scopeByDefault[scope] = value;
        }
        if (savedPrefs.audio_timbre_explicit === true && VALID_AUDIO_TIMBRES.has(savedPrefs.audio_timbre)) {
          userSelectedTimbre = savedPrefs.audio_timbre;
        } else if (savedPrefs.audio_timbre_explicit === undefined && savedPrefs.audio_timbre === 'harpsichord') {
          // Legacy v3 always persisted audio_timbre:'organ' by default; only 'harpsichord' implies an explicit legacy pick.
          userSelectedTimbre = 'harpsichord';
        }
        if (typeof savedPrefs.reviewer === 'string') userPrefs.reviewer = savedPrefs.reviewer;
        if (typeof savedPrefs.audio_bar_open === 'boolean') {
          audioBarOpen = savedPrefs.audio_bar_open;
        }
        audioPrefs = sanitizeAudioPrefs({
          speed: savedPrefs.audio_speed,
          timbre: userSelectedTimbre || defaultAudioTimbre,
          loop: savedPrefs.audio_loop,
        }, defaultAudioTimbre);
        positionPrefs = sanitizePositionPrefs({
          sort: savedPrefs.position_sort,
          ruler: savedPrefs.position_ruler,
        }, defaultPosPrefs);
      }
    } catch {}
    let prefs = sanitizePrefs({
      ...userPrefs,
      scope: scopeByDefault[templateScope],
      zones: META.defaults?.zones === 'edit' ? 'edit' : userPrefs.zones,
    }, META.defaults);
    let appliedScope = null;
    let appliedSortOrder = null;

    const ui = {
      hoveredId: null,
      hoveredMeasureId: null,
      hoveredZoneId: null,
      pinnedId: null,
      pinnedMeasureId: null,
      selectedZoneId: null,
      drawMode: false,
      undoStack: [],
      hoverEls: [],
      selectedEls: [],
      activeItemEl: null,
      saveFailed: false,
      dirtySinceExport: false,
      dirtySinceLoad: false,
    };
    const diskSync = { available: false, timer: null, syncSeq: 0 };

    const audioRuntime = {
      ctx: null,
      masterGain: null,
      organWave: null,
      pianoWave: null,
      token: 0,
      run: null,
      reanchorTimer: null,
      mutedStaves: new Set(),
      barOpen: audioBarOpen,
      barDismissedForRun: false,
      activeNoteIds: new Set(),
      activeNoteEls: [],
      activeMeasureId: null,
      activeMeasureEls: [],
    };

    function showSaveStatus(message, { pass = false, warning = false } = {}) {
      const status = document.getElementById('save-status');
      if (!status) return;
      status.textContent = message;
      status.classList.toggle('pass', pass);
      status.classList.toggle('major', !pass && (warning || ui.saveFailed));
    }

    function persistLocalState() {
      try {
        localStorage.setItem(STATE_KEY, JSON.stringify({ ...state, meta: retainedMeta(), saved_utc: localSavedUtc }));
        ui.saveFailed = false;
      } catch {
        ui.saveFailed = true;
      }
    }

    function diskPayload() {
      return {
        ...buildPayload(), storage_key: STATE_KEY, saved_utc: localSavedUtc,
        mei_edit_baselines: state.mei_edit_baselines,
      };
    }

    async function postDiskState(seq, { keepalive = false, backfill = false } = {}) {
      try {
        const payload = diskPayload();
        const body = backfill ? { entries: { [STATE_KEY]: payload }, mode: 'merge' } : {
          storage_key: STATE_KEY, saved_utc: localSavedUtc,
          clear: !hasReviewActivity(state), payload,
        };
        const res = await fetch(API_PATH, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body), keepalive,
        });
        if (!res.ok) throw new Error('Review sync request failed');
        const data = await res.json();
        if (data?.server !== true || data.ok !== true) throw new Error('Review sync response invalid');
        if (seq === diskSync.syncSeq && (!backfill || data.stored_keys?.includes(STATE_KEY))) {
          showSaveStatus('Disk synced ' + new Date().toTimeString().slice(0, 5), { pass: true });
        }
      } catch {
        if (seq === diskSync.syncSeq) {
          showSaveStatus(ui.saveFailed ? 'Save failed — Export JSON' : 'Disk sync failed (saved locally)', { warning: true });
        }
      }
    }

    function flushDiskState(keepalive = false) {
      if (diskSync.timer === null) return;
      clearTimeout(diskSync.timer);
      diskSync.timer = null;
      void postDiskState(diskSync.syncSeq, { keepalive });
    }

    function saveState() {
      ui.dirtySinceExport = true;
      ui.dirtySinceLoad = true;
      localSavedUtc = new Date().toISOString();
      persistLocalState();
      showSaveStatus(ui.saveFailed ? 'Local save failed — Export JSON' : 'Autosaved ' + new Date().toTimeString().slice(0, 5));
      if (diskSync.available) {
        diskSync.syncSeq++;
        if (diskSync.timer !== null) clearTimeout(diskSync.timer);
        diskSync.timer = setTimeout(flushDiskState, 225);
      }
    }

    async function connectDiskSync() {
      if (typeof fetch !== 'function' || !['http:', 'https:'].includes(globalThis.location?.protocol)) return;
      let data;
      try {
        const res = await fetch(apiUrl('key=' + encodeURIComponent(STATE_KEY)), { cache: 'no-store' });
        if (!res.ok) return;
        data = await res.json();
        if (data?.server !== true) return;
      } catch {
        return;
      }
      diskSync.available = true;
      const entry = data.entry;
      const localMs = reviewTimestamp(localSavedUtc);
      const serverMs = reviewTimestamp(entry?.saved_utc);
      if (ui.dirtySinceLoad) {
        // A save (including a clear) can happen while the initial GET is in flight.
        void postDiskState(++diskSync.syncSeq);
      } else if (shouldHydrateFromServer(state, localSavedUtc, entry, ui.dirtySinceLoad)) {
        try {
          // Reconciliation handles targets that changed since the disk snapshot was saved.
          const parsed = parseImportPayload(entry, { bsb_stem: META.bsb_stem, unit_id: META.unit_id });
          const hydrated = reconcileSavedState({
            ...entry, ...parsed,
            stale_mei_edits: state.stale_mei_edits,
            stale_legacy_mei_edit_targets: state.stale_legacy_mei_edit_targets,
          }, baseline);
          Object.assign(state, hydrated);
          if (isPlainObject(entry.meta)) state.saved_meta = { ...entry.meta };
          localSavedUtc = entry.saved_utc;
          persistLocalState();
          refreshReviewUi();
          refreshStaleBanner();
          showSaveStatus(ui.saveFailed ? 'Loaded from disk (local save failed)' : 'Loaded from disk', { pass: !ui.saveFailed });
        } catch {
          // Keep the local review when a disk snapshot cannot be imported.
        }
      } else if (!hasReviewActivity(state) && hasReviewActivity(entry) &&
          Number.isFinite(localMs) && (!Number.isFinite(serverMs) || localMs >= serverMs)) {
        // Propagate a newer local clear that did not reach disk before reload.
        void postDiskState(++diskSync.syncSeq);
      } else if (hasReviewActivity(state) && (
        !hasReviewActivity(entry) || !Number.isFinite(serverMs) || localMs > serverMs
      )) {
        void postDiskState(++diskSync.syncSeq, { backfill: true });
      } else if (entry && Number.isFinite(localMs) && localMs === serverMs) {
        showSaveStatus('Disk synced ' + new Date().toTimeString().slice(0, 5), { pass: true });
      } else if (!hasReviewActivity(state) && !hasReviewActivity(entry)) {
        showSaveStatus('Disk sync ready', { pass: true });
      }
    }

    function savePrefs() {
      try {
        const next = {
          ...userPrefs,
          scope_by_default: scopeByDefault,
          audio_speed: audioPrefs.speed,
          audio_loop: audioPrefs.loop,
          audio_bar_open: audioRuntime.barOpen,
          position_sort: positionPrefs.sort,
          position_ruler: positionPrefs.ruler,
          reviewer: userPrefs.reviewer || '',
        };
        if (userSelectedTimbre) {
          next.audio_timbre = userSelectedTimbre;
          next.audio_timbre_explicit = true;
        }
        localStorage.setItem(PREFS_KEY, JSON.stringify(next));
      } catch {}
    }

    function setPref(key, value) {
      prefs[key] = value;
      if (key === 'scope') scopeByDefault[templateScope] = value;
      else if (key !== 'zones' || value !== 'edit') userPrefs[key] = value;
    }

    if (typeof globalThis.addEventListener === 'function') {
      globalThis.addEventListener('beforeunload', (e) => {
        if (ui.saveFailed && ui.dirtySinceExport) {
          e.preventDefault();
          e.returnValue = '';
        }
      });
    }

    /* ---------- Effective Zone & @facs Resolution ---------- */
    function getEffectiveFacsZoneForMeasure(mid) {
      if (!mid) return '';
      const raw = hasOwn(state.facs_links, mid)
        ? state.facs_links[mid]
        : (hasOwn(ORIG_FACS_LINKS, mid) ? ORIG_FACS_LINKS[mid] : '');
      if (raw && hasOwn(state.zone_edits, raw) && state.zone_edits[raw].action === 'delete') {
        return '';
      }
      return raw || '';
    }

    function getLinkedMeasuresForZone(zid) {
      const out = [];
      for (const mid of Object.keys(MEASURE_INFO)) {
        if (getEffectiveFacsZoneForMeasure(mid) === zid) out.push(mid);
      }
      return out;
    }

    function getActiveZones() {
      const out = [];
      const seen = new Set();
      for (const zid of Object.keys(ORIG_ZONES)) {
        seen.add(zid);
        const orig = ORIG_ZONES[zid];
        const ed = hasOwn(state.zone_edits, zid) ? state.zone_edits[zid] : null;
        if (ed && ed.action === 'delete') continue;
        const linked = getLinkedMeasuresForZone(zid);
        const mid = linked[0] || '';
        const mInfo = mid && hasOwn(MEASURE_INFO, mid) ? MEASURE_INFO[mid] : null;
        out.push({
          zone_id: zid,
          ulx: ed ? ed.ulx : orig.ulx,
          uly: ed ? ed.uly : orig.uly,
          lrx: ed ? ed.lrx : orig.lrx,
          lry: ed ? ed.lry : orig.lry,
          measure_id: mid,
          measure_n: mInfo ? mInfo.measure_n : '',
          system: (mInfo && mInfo.system) || (ed && ed.system) || orig.system || 0,
          isEdited: Boolean(ed),
          isAdded: false,
        });
      }
      for (const zid of Object.keys(state.zone_edits)) {
        if (seen.has(zid)) continue;
        const ed = state.zone_edits[zid];
        if (!ed || ed.action !== 'add') continue;
        const linked = getLinkedMeasuresForZone(zid);
        const mid = linked[0] || '';
        const mInfo = mid && hasOwn(MEASURE_INFO, mid) ? MEASURE_INFO[mid] : null;
        out.push({
          zone_id: zid,
          ulx: ed.ulx,
          uly: ed.uly,
          lrx: ed.lrx,
          lry: ed.lry,
          measure_id: mid,
          measure_n: mInfo ? mInfo.measure_n : '',
          system: (mInfo && mInfo.system) || ed.system || 0,
          isEdited: true,
          isAdded: true,
        });
      }
      return out;
    }

    function getZoneById(zid) {
      return getActiveZones().find((z) => z.zone_id === zid) || null;
    }

    function pushZoneUndoSnapshot() {
      ui.undoStack.push({
        zone_edits: cloneZoneEditsMap(state.zone_edits),
        facs_links: makeDict(state.facs_links),
        selectedZoneId: ui.selectedZoneId,
      });
      if (ui.undoStack.length > 50) ui.undoStack.shift();
      const undoBtn = document.getElementById('zone-undo-btn');
      if (undoBtn) undoBtn.disabled = ui.undoStack.length === 0;
    }

    function setZoneRect(zid, rect, { systemHint = 0 } = {}) {
      const clamped = clampZoneRect(rect, SURFACE_BOUNDS);
      if (hasOwn(ORIG_ZONES, zid)) {
        const orig = ORIG_ZONES[zid];
        if (
          clamped.ulx === orig.ulx &&
          clamped.uly === orig.uly &&
          clamped.lrx === orig.lrx &&
          clamped.lry === orig.lry
        ) {
          delete state.zone_edits[zid];
        } else {
          state.zone_edits[zid] = {
            action: 'update',
            ulx: clamped.ulx,
            uly: clamped.uly,
            lrx: clamped.lrx,
            lry: clamped.lry,
          };
        }
      } else {
        const prevSys = hasOwn(state.zone_edits, zid) ? (state.zone_edits[zid].system || 0) : 0;
        state.zone_edits[zid] = {
          action: 'add',
          ulx: clamped.ulx,
          uly: clamped.uly,
          lrx: clamped.lrx,
          lry: clamped.lry,
          system: systemHint || prevSys || 0,
        };
      }
    }

    function setMeasureFacsLink(mid, zid) {
      if (!mid || !hasOwn(MEASURE_INFO, mid)) return;
      const orig = hasOwn(ORIG_FACS_LINKS, mid) ? (ORIG_FACS_LINKS[mid] || '') : '';
      if ((zid || '') === orig) delete state.facs_links[mid];
      else state.facs_links[mid] = zid || '';
    }

    function nextCustomZoneId() {
      const taken = new Set([
        ...Object.keys(ORIG_ZONES),
        ...Object.keys(state.zone_edits),
        ...EXISTING_MEI_IDS,
      ]);
      const baseTag = FACS_DATA.surface_id || META.physical_bsb_stem || META.bsb_stem || ('p' + (META.printed_page || 1));
      const pageTag = META.unit_id ? (META.unit_id + '_' + baseTag) : baseTag;
      return allocateCustomZoneId(pageTag, taken);
    }

    function countZoneChanges() {
      let n = Object.keys(state.zone_edits).length;
      for (const [mid, zid] of Object.entries(state.facs_links)) {
        const orig = hasOwn(ORIG_FACS_LINKS, mid) ? (ORIG_FACS_LINKS[mid] || '') : '';
        if (zid !== orig) n++;
      }
      return n;
    }

    function measureHasZoneEdit(mid) {
      if (!mid) return false;
      if (hasOwn(state.facs_links, mid)) return true;
      const origZid = hasOwn(ORIG_FACS_LINKS, mid) ? ORIG_FACS_LINKS[mid] : '';
      const curZid = getEffectiveFacsZoneForMeasure(mid);
      return Boolean((origZid && hasOwn(state.zone_edits, origZid)) || (curZid && hasOwn(state.zone_edits, curZid)));
    }

    const topbar = document.querySelector('.topbar');
    const settingsBar = document.getElementById('settings-bar');
    const canObserveHeight = typeof ResizeObserver === 'function';
    function syncTopbarHeight() {
      if (!topbar) return;
      const height = topbar.offsetHeight + 'px';
      document.documentElement.style.setProperty('--topbar-height', height);
      settingsBar?.style.setProperty('--topbar-height', height);
    }

    function updateInspectorBar() {
      document.getElementById('inspector-row')?.classList.toggle('is-hidden',
        prefs.zones !== 'edit' && !(ui.pinnedId || ui.pinnedMeasureId || ui.selectedZoneId));
      const syncEl = document.getElementById('sync-status');
      const clearBtn = document.getElementById('sync-clear-btn');
      if (syncEl) {
        const activeId = ui.hoveredId || ui.pinnedId;
        const activeM = ui.hoveredMeasureId || ui.pinnedMeasureId;
        const activeZ = ui.hoveredZoneId || ui.selectedZoneId || (activeM ? getEffectiveFacsZoneForMeasure(activeM) : '');
        if (!activeId && !activeZ) {
          syncEl.textContent = 'Hover or click score / XML / zone to cross-highlight';
        } else {
          const parts = [];
          parts.push(ui.hoveredId || ui.hoveredZoneId ? 'Hover:' : 'Pinned:');
          if (activeM && hasOwn(MEASURE_INFO, activeM) && MEASURE_INFO[activeM].measure_n) {
            parts.push('m.' + MEASURE_INFO[activeM].measure_n);
          }
          if (activeId) parts.push('#' + activeId);
          if (activeZ) parts.push('zone:' + activeZ);
          syncEl.textContent = parts.join(' · ');
        }
      }
      if (clearBtn) {
        clearBtn.classList.toggle('is-hidden', !(ui.pinnedId || ui.selectedZoneId));
      }

      updateZoneToolbar();
      if (!canObserveHeight) syncTopbarHeight();
    }

    function updateZoneToolbar() {
      const zBar = document.getElementById('zone-toolbar');
      if (!zBar) return;
      const showZoneBar = prefs.zones === 'edit';
      zBar.classList.toggle('is-hidden', !showZoneBar);
      const undoBtn = document.getElementById('zone-undo-btn');
      if (undoBtn) undoBtn.disabled = ui.undoStack.length === 0;
      if (!showZoneBar) return;

      const integrity = document.getElementById('zone-integrity-badge');
      if (integrity) {
        const unlinked = Object.keys(MEASURE_INFO).filter((mid) => !getEffectiveFacsZoneForMeasure(mid)).length;
        const unused = getActiveZones().filter((z) => !z.measure_id).length;
        integrity.textContent = 'Unlinked: ' + unlinked + ' · Unused: ' + unused;
        integrity.classList.toggle('is-hidden', unlinked === 0 && unused === 0);
      }

      const z = ui.selectedZoneId ? getZoneById(ui.selectedZoneId) : null;
      const idLbl = document.getElementById('zone-active-id');
      const mSel = document.getElementById('zone-measure-select');
      const inUlx = document.getElementById('zone-ulx');
      const inUly = document.getElementById('zone-uly');
      const inLrx = document.getElementById('zone-lrx');
      const inLry = document.getElementById('zone-lry');
      const resetBtn = document.getElementById('zone-reset-btn');
      const delBtn = document.getElementById('zone-delete-btn');
      const drawBtn = document.getElementById('zone-draw-btn');

      if (drawBtn) {
        drawBtn.classList.toggle('draw-active', ui.drawMode);
        drawBtn.textContent = ui.drawMode ? 'Drawing… (Esc)' : '+ Draw Zone';
      }
      if (idLbl) idLbl.textContent = z ? z.zone_id + (z.isEdited ? ' *' : '') : 'Select a box or Draw Zone';

      const disabled = !z;
      for (const inp of [mSel, inUlx, inUly, inLrx, inLry, resetBtn, delBtn]) {
        if (inp) inp.disabled = disabled;
      }
      if (z) {
        if (mSel) mSel.value = z.measure_id || '';
        if (inUlx) inUlx.value = String(z.ulx);
        if (inUly) inUly.value = String(z.uly);
        if (inLrx) inLrx.value = String(z.lrx);
        if (inLry) inLry.value = String(z.lry);
      } else {
        if (mSel) mSel.value = '';
        for (const inp of [inUlx, inUly, inLrx, inLry]) {
          if (inp) inp.value = '';
        }
      }
    }

    /* ---------- View Prefs Wiring ---------- */
    function applyPrefs(persist = false) {
      prefs = sanitizePrefs(prefs, META.defaults);
      document.body.dataset.layout = prefs.layout;
      document.body.dataset.scope = prefs.scope;
      document.body.dataset.raw = prefs.raw;
      document.body.dataset.code = prefs.code;
      document.body.dataset.zoom = prefs.zoom;
      document.body.dataset.zones = prefs.zones;

      if (prefs.zones !== 'edit' && ui.drawMode) {
        ui.drawMode = false;
      }

      for (const seg of document.querySelectorAll('.seg[data-setting]')) {
        const key = seg.dataset.setting;
        for (const btn of seg.querySelectorAll('button[data-val]')) {
          btn.classList.toggle('active', btn.dataset.val === prefs[key]);
        }
      }
      const rawBtn = document.getElementById('toggle-raw-btn');
      if (rawBtn) {
        const rawShown = prefs.raw === 'shown';
        rawBtn.classList.toggle('active', rawShown);
        rawBtn.setAttribute('aria-pressed', rawShown ? 'true' : 'false');
        rawBtn.textContent = rawShown ? 'Raw OMR: Shown' : 'Raw OMR: Hidden';
      }

      const scopeChanged = appliedScope !== prefs.scope;
      appliedScope = prefs.scope;
      if (scopeChanged) {
        for (const sec of document.querySelectorAll('.system-block')) {
          sec.classList.remove('force-bars-open', 'force-bars-closed');
          const b = sec.querySelector('[data-action="toggle-sys-bars"]');
          if (b) b.setAttribute('aria-expanded', prefs.scope === 'system' ? 'false' : 'true');
        }
      }
      const fullFacsEditBtn = document.getElementById('full-facs-edit-toggle');
      if (fullFacsEditBtn) {
        const isEditing = prefs.zones === 'edit';
        fullFacsEditBtn.classList.toggle('active', isEditing);
        fullFacsEditBtn.setAttribute('aria-pressed', isEditing ? 'true' : 'false');
        fullFacsEditBtn.textContent = isEditing ? 'Editing Boxes (Switch to View)' : 'Enable Edit Boxes';
      }
      renderAllZoneOverlays();
      applyPositionUi();
      updateInspectorBar();
      if (persist) savePrefs();
    }

    function applySortOrder() {
      const sortFlagged = positionPrefs.sort === 'flagged' && POS_DATA.hasFlags;
      const cmp = (a, b) => {
        if (sortFlagged) {
          const fa = a.dataset.posFlagged === '1' ? 0 : 1;
          const fb = b.dataset.posFlagged === '1' ? 0 : 1;
          if (fa !== fb) return fa - fb;
          if (fa === 0) {
            const sa = Number(a.dataset.posScore ?? 1);
            const sb = Number(b.dataset.posScore ?? 1);
            if (sa !== sb) return sa - sb;
          }
        }
        return (Number(a.dataset.origIndex) || 0) - (Number(b.dataset.origIndex) || 0);
      };
      for (const grid of document.querySelectorAll('.bar-grid')) {
        const cards = [...grid.querySelectorAll('.bar-card')];
        if (cards.length > 1 && typeof grid.appendChild === 'function') {
          cards.sort(cmp);
          for (const c of cards) {
            c.remove?.();
            grid.appendChild(c);
          }
        }
      }
      const mainEl = document.querySelector('main');
      const systems = [...document.querySelectorAll('.system-block')];
      if (mainEl && systems.length > 1 && typeof mainEl.appendChild === 'function') {
        systems.sort(cmp);
        for (const s of systems) {
          s.remove?.();
          mainEl.appendChild(s);
        }
      }
    }

    function renderStaffRuler(svg) {
      if (!svg || typeof document.createElementNS !== 'function') return;
      if (positionPrefs.ruler !== 'on' || !POS_DATA.hasRulers) {
        if (typeof svg.replaceChildren === 'function') svg.replaceChildren();
        return;
      }
      const sysKey = String(svg.dataset.system || '');
      const sysRuler = POS_DATA.rulersBySystem[sysKey];
      if (!sysRuler || !Array.isArray(sysRuler.staves)) {
        if (typeof svg.replaceChildren === 'function') svg.replaceChildren();
        return;
      }
      const crop = parseCropBox(svg);
      const mid = svg.dataset.measureId || '';
      const frag = [];
      const vbW = Math.max(1, crop.x2 - crop.x1);
      const labelFont = Math.max(14, Math.min(26, Math.round(vbW / 45)));

      for (const st of sysRuler.staves) {
        const lines = Array.isArray(st.lines) ? st.lines : [];
        const labels = Array.isArray(st.line_labels) ? st.line_labels : [];
        const sp = Number(st.median_spacing) || 18.4;
        for (let k = 0; k < lines.length; k++) {
          const pts = lines[k];
          if (!Array.isArray(pts) || pts.length < 2) continue;
          const ptsStr = pts.map((p) => p[0] + ',' + p[1]).join(' ');
          frag.push(svgEl('polyline', { class: 'ruler-line', points: ptsStr }));
          // Place pitch label near left edge of crop box
          const nearPt = pts.find((p) => p[0] >= crop.x1) || pts[0];
          if (nearPt && labels[k]) {
            const lbl = svgEl('text', {
              class: 'ruler-label',
              x: Math.max(crop.x1 + 4, nearPt[0] + 2),
              y: nearPt[1] - 3,
              style: 'font-size:' + labelFont + 'px',
            });
            lbl.textContent = labels[k];
            frag.push(lbl);
          }
        }
        // Faint dashed ledger guides one line above L5 and one line below L1
        if (lines.length === 5 && lines[0].length >= 2 && lines[4].length >= 2) {
          const topLedger = lines[0].map((p) => p[0] + ',' + (p[1] - sp).toFixed(1)).join(' ');
          const botLedger = lines[4].map((p) => p[0] + ',' + (p[1] + sp).toFixed(1)).join(' ');
          frag.push(svgEl('polyline', { class: 'ruler-ledger', points: topLedger }));
          frag.push(svgEl('polyline', { class: 'ruler-ledger', points: botLedger }));
        }
      }

      // Draw flagged note markers (red = encoded, green dashed = best printed candidate)
      const measureEntries = mid
        ? (POS_DATA.measures[mid] ? [POS_DATA.measures[mid]] : [])
        : Object.values(POS_DATA.measures).filter((m) => String(m?.system) === sysKey);
      for (const mRec of measureEntries) {
        for (const fn of (mRec?.flagged_notes || [])) {
          if (!Number.isFinite(fn?.surf_x) || !Number.isFinite(fn?.surf_y_enc)) continue;
          if (fn.surf_x < crop.x1 - 20 || fn.surf_x > crop.x2 + 20) continue;
          const r = 11;
          frag.push(svgEl('circle', {
            class: 'ruler-mark-enc',
            cx: fn.surf_x,
            cy: fn.surf_y_enc,
            r,
          }));
          if (Number.isFinite(fn.surf_y_best)) {
            frag.push(svgEl('circle', {
              class: 'ruler-mark-best',
              cx: fn.surf_x,
              cy: fn.surf_y_best,
              r,
            }));
          }
        }
      }
      if (typeof svg.replaceChildren === 'function') svg.replaceChildren(...frag);
    }

    function renderAllStaffRulers() {
      for (const svg of document.querySelectorAll('.facs-ruler-svg')) {
        renderStaffRuler(svg);
      }
    }

    function applyPositionUi() {
      document.body.dataset.sort = positionPrefs.sort;
      document.body.dataset.ruler = positionPrefs.ruler;
      const sortBtn = document.getElementById('toggle-sort-btn');
      if (sortBtn) {
        const isFlagged = positionPrefs.sort === 'flagged';
        sortBtn.classList.toggle('active', isFlagged);
        sortBtn.setAttribute('aria-pressed', isFlagged ? 'true' : 'false');
        sortBtn.textContent = isFlagged ? 'Order: Flagged first' : 'Order: Score';
      }
      const rulerBtn = document.getElementById('toggle-ruler-btn');
      if (rulerBtn) {
        const isOn = positionPrefs.ruler === 'on';
        rulerBtn.classList.toggle('active', isOn);
        rulerBtn.setAttribute('aria-pressed', isOn ? 'true' : 'false');
        rulerBtn.textContent = isOn ? 'Ruler: On' : 'Ruler: Off';
      }
      if (appliedSortOrder !== positionPrefs.sort) {
        appliedSortOrder = positionPrefs.sort;
        applySortOrder();
      }
      renderAllStaffRulers();
    }

    for (const seg of document.querySelectorAll('.seg[data-setting]')) {
      const key = seg.dataset.setting;
      for (const btn of seg.querySelectorAll('button[data-val]')) {
        btn.addEventListener('click', () => {
          setPref(key, btn.dataset.val);
          applyPrefs(true);
          applyFilter();
        });
      }
    }

    const rawToggleBtn = document.getElementById('toggle-raw-btn');
    if (rawToggleBtn) {
      rawToggleBtn.addEventListener('click', () => {
        setPref('raw', prefs.raw === 'shown' ? 'hidden' : 'shown');
        applyPrefs(true);
      });
    }

    const sortToggleBtn = document.getElementById('toggle-sort-btn');
    if (sortToggleBtn) {
      sortToggleBtn.addEventListener('click', () => {
        positionPrefs.sort = positionPrefs.sort === 'flagged' ? 'score' : 'flagged';
        applyPositionUi();
        savePrefs();
      });
    }

    const rulerToggleBtn = document.getElementById('toggle-ruler-btn');
    if (rulerToggleBtn) {
      rulerToggleBtn.addEventListener('click', () => {
        positionPrefs.ruler = positionPrefs.ruler === 'on' ? 'off' : 'on';
        applyPositionUi();
        savePrefs();
      });
    }

    /* ---------- Stats, Conflicts & Export ---------- */
    function findOverlappingMeiEdits() {
      const overlaps = [];
      for (const sec of document.querySelectorAll('.system-block')) {
        const sn = sec.dataset.system;
        if (!hasOwn(state.system_mei_edits, sn)) continue;
        const bars = [...sec.querySelectorAll('.bar-card')]
          .filter((c) => hasOwn(state.measure_mei_edits, c.dataset.barId))
          .map((c) => ({ bar_id: c.dataset.barId, measure_n: c.dataset.measureN }));
        if (bars.length) {
          overlaps.push({
            system: Number(sn),
            bar_range: sec.dataset.barRange || '',
            bars,
          });
        }
      }
      return overlaps;
    }

    function gradeIsStale(rec, expected) {
      if (!rec || typeof rec !== 'object') return false;
      if (rec.stale === true) return true;
      return checkTargetStaleness(rec, expected);
    }

    function computeStats() {
      const cards = [...document.querySelectorAll('.bar-card')];
      let pass = 0;
      let minor = 0;
      let major = 0;
      let unresolved = 0;
      let stale = 0;
      const seenBarIds = new Set();
      for (const card of cards) {
        seenBarIds.add(card.dataset.barId);
        const rec = state.grades[card.dataset.barId];
        const g = rec?.grade || '';
        const expected = (META.measure_target_hashes || {})[card.dataset.barId];
        if (gradeIsStale(rec, expected)) {
          stale++;
          if (g === 'minor') minor++;
          else if (g === 'major') major++;
          if (evaluateNoteBlocking(rec)) unresolved++;
          continue;
        }
        if (evaluateNoteBlocking(rec)) unresolved++;
        if (g === 'pass' && !evaluateNoteBlocking(rec)) pass++;
        else if (g === 'minor') minor++;
        else if (g === 'major') major++;
      }
      let obsoleteTargets = 0;
      for (const [id, rec] of Object.entries(state.grades || {})) {
        if (seenBarIds.has(id)) continue;
        const g = rec?.grade || '';
        if (!g && !String(rec?.note || '').trim()) continue;
        obsoleteTargets++;
        stale++;
        if (g === 'minor') minor++;
        else if (g === 'major') major++;
        if (evaluateNoteBlocking(rec)) unresolved++;
      }
      const graded = pass + minor + major;
      const exact = graded ? ((100 * pass) / graded).toFixed(1) + '%' : '–';
      const ok = graded ? ((100 * (pass + minor)) / graded).toFixed(1) + '%' : '–';

      const sysBlocks = [...document.querySelectorAll('.system-block')];
      let sysGraded = 0;
      let sysPass = 0;
      let sysMinor = 0;
      let sysMajor = 0;
      const seenSysIds = new Set();
      for (const sec of sysBlocks) {
        seenSysIds.add(String(sec.dataset.system));
        const rec = state.system_grades[sec.dataset.system];
        const g = rec?.grade || '';
        const expected = (META.system_target_hashes || {})[String(sec.dataset.system)];
        if (gradeIsStale(rec, expected)) {
          stale++;
          if (g === 'minor') sysMinor++;
          else if (g === 'major') sysMajor++;
          if (evaluateNoteBlocking(rec)) unresolved++;
          continue;
        }
        if (g) sysGraded++;
        if (evaluateNoteBlocking(rec)) unresolved++;
        if (g === 'pass' && !evaluateNoteBlocking(rec)) sysPass++;
        else if (g === 'minor') sysMinor++;
        else if (g === 'major') sysMajor++;
      }
      for (const [id, rec] of Object.entries(state.system_grades || {})) {
        if (seenSysIds.has(String(id))) continue;
        const g = rec?.grade || '';
        if (!g && !String(rec?.note || '').trim()) continue;
        obsoleteTargets++;
        stale++;
        if (g === 'minor') sysMinor++;
        else if (g === 'major') sysMajor++;
        if (evaluateNoteBlocking(rec)) unresolved++;
      }
      const meiEdits = Object.keys(state.measure_mei_edits).length + Object.keys(state.system_mei_edits).length;
      const zoneEditsCount = countZoneChanges();
      const issues = minor + major + sysMinor + sysMajor + unresolved + stale;
      return {
        total: cards.length,
        graded,
        pass,
        minor,
        major,
        exact,
        ok,
        total_systems: sysBlocks.length,
        sys_graded: sysGraded,
        sys_pass: sysPass,
        sys_minor: sysMinor,
        sys_major: sysMajor,
        mei_edits: meiEdits,
        zone_edits: zoneEditsCount,
        overlapping_mei_edits: findOverlappingMeiEdits().length,
        unresolved_notes: unresolved,
        stale_targets: stale,
        obsolete_targets: obsoleteTargets,
        issues,
      };
    }

    function retainedMeta() {
      const meta = { ...META };
      const saved = state.saved_meta || {};
      const hashes = META.measure_target_hashes || {};
      const sysHashes = META.system_target_hashes || {};
      const recordStaleOrUnhashed = (id, rec, expectedMap) => {
        if (!rec || typeof rec !== 'object') return false;
        if (rec.stale === true || rec.obsolete === true) return true;
        if (!rec.target_sha256 && (rec.grade || rec.note)) return true;
        const expected = expectedMap[id] || expectedMap[String(id)];
        return Boolean(rec.target_sha256 && expected && rec.target_sha256 !== expected);
      };
      const unhashedOrStale = Object.entries(state.grades || {}).some(([id, rec]) => recordStaleOrUnhashed(id, rec, hashes))
        || Object.entries(state.system_grades || {}).some(([id, rec]) => recordStaleOrUnhashed(id, rec, sysHashes));
      if (unhashedOrStale && typeof saved.mei_sha256 === 'string' && saved.mei_sha256) {
        meta.mei_sha256 = saved.mei_sha256;
      }
      return meta;
    }

    function buildPayload() {
      const legacy = state.legacy_mei_edit_targets;
      return {
        meta: retainedMeta(),
        view_settings: prefs,
        summary: computeStats(),
        exported_utc: new Date().toISOString(),
        overlapping_mei_edits: findOverlappingMeiEdits(),
        system_grades: state.system_grades,
        grades: state.grades,
        system_mei_edits: state.system_mei_edits,
        measure_mei_edits: state.measure_mei_edits,
        zone_edits: state.zone_edits,
        facs_links: state.facs_links,
        ...(legacy.systems.length || legacy.measures.length ? { legacy_mei_edit_targets: legacy } : {}),
      };
    }

    function buildTextSummary() {
      const s = computeStats();
      const overlaps = findOverlappingMeiEdits();
      const overlapBySys = new Map(overlaps.map((o) => [String(o.system), o]));
      const lines = [
        '# MEI Review: ' + META.bsb_stem + ' (DdT p. ' + META.printed_page + ') [' + META.review_id + ']',
        'Systems: ' + s.sys_graded + '/' + s.total_systems + ' graded (Pass:' + s.sys_pass + ' Minor:' + s.sys_minor + ' Major:' + s.sys_major + ') | ' +
        'Bars: ' + s.graded + '/' + s.total + ' graded (Pass:' + s.pass + ' Minor:' + s.minor + ' Major:' + s.major + ' | Exact:' + s.exact + ') | MEI XML Edits: ' + s.mei_edits +
        (s.zone_edits ? ' | Zone Edits: ' + s.zone_edits : ''),
      ];
      if (s.issues || s.unresolved_notes || s.stale_targets) {
        lines.push(
          'Open review items: ' + s.issues
          + ' (unresolved notes: ' + s.unresolved_notes
          + ', stale targets: ' + s.stale_targets
          + (s.obsolete_targets ? ', obsolete targets: ' + s.obsolete_targets : '')
          + ')'
        );
      }
      if (overlaps.length) {
        const desc = overlaps
          .map((o) => 'System ' + o.system + ' (' + o.bars.map((b) => 'm.' + b.measure_n).join(', ') + ')')
          .join('; ');
        lines.push('WARNING: Overlapping system + measure MEI edits (reconcile before applying): ' + desc);
      }

      const zoneDiffText = buildZoneDiffs(ORIG_ZONES, state.zone_edits, ORIG_FACS_LINKS, state.facs_links);
      if (zoneDiffText) {
        lines.push(
          '',
          'Facsimile Zone & @facs Edits (' + (FACS_DATA.surface_id || META.bsb_stem) + '):',
          '```diff\n' + zoneDiffText + '\n```'
        );
      }

      const sysItems = [];
      for (const sec of document.querySelectorAll('.system-block')) {
        const sn = sec.dataset.system;
        const rng = sec.dataset.barRange || '';
        const rec = state.system_grades[sn] || { grade: '', note: '' };
        const hasEdited = hasOwn(state.system_mei_edits, sn);
        const edited = hasEdited ? state.system_mei_edits[sn] : '';
        const note = String(rec.note ?? '').replace(/\s+/g, ' ').trim();
        if (rec.grade === 'minor' || rec.grade === 'major' || note || hasEdited) {
          let head = '- System ' + sn + ' (' + rng + ') [' + (rec.grade || 'ungraded') + ']';
          if (note) head += ': ' + note;
          if (hasEdited) head += ' [MEI EDITED]';
          const ov = overlapBySys.get(sn);
          if (ov) {
            head += ' [CONFLICT: overlaps bar edits ' + ov.bars.map((b) => 'm.' + b.measure_n).join(', ') + ']';
          }
          sysItems.push(head);
          if (hasEdited) {
            sysItems.push('```diff\n' + buildUnifiedDiff(ORIG_MEI.systems[sn] || '', edited) + '\n```');
          }
        }
      }
      if (sysItems.length) {
        lines.push('', 'System-Wide Reviews & Edits:', ...sysItems);
      }

      const barItems = [];
      const barTokens = [];
      for (const card of document.querySelectorAll('.bar-card')) {
        const id = card.dataset.barId;
        const mn = card.dataset.measureN;
        const sys = card.dataset.system;
        const rec = state.grades[id] || { grade: '', note: '' };
        const hasEdited = hasOwn(state.measure_mei_edits, id);
        const edited = hasEdited ? state.measure_mei_edits[id] : '';
        const g = rec.grade || '';
        const note = String(rec.note ?? '').replace(/\s+/g, ' ').trim();
        barTokens.push('m.' + mn + ':' + (g || '-') + (hasEdited ? '*' : ''));
        if (g === 'minor' || g === 'major' || note || hasEdited) {
          let head = '- m.' + mn + ' (sys ' + sys + ', ' + id + ') [' + (g || 'ungraded') + ']';
          if (note) head += ': ' + note;
          if (hasEdited) head += ' [MEI EDITED]';
          if (hasEdited && overlapBySys.has(sys)) head += ' [CONFLICT: overlaps System ' + sys + ' edit]';
          barItems.push(head);
          if (hasEdited) {
            barItems.push('```diff\n' + buildUnifiedDiff(ORIG_MEI.measures[id] || '', edited) + '\n```');
          }
        }
      }
      if (barItems.length) {
        lines.push('', 'Measure-Level Issues & Edits:', ...barItems);
      } else if (!sysItems.length && !zoneDiffText) {
        lines.push('', 'Issues & Edits: (none)');
      }
      lines.push('', 'Bar Grades: ' + barTokens.join(' '));
      return lines.join('\n');
    }

    function refreshExportBox() {
      const ta = document.getElementById('export-text');
      if (!ta) return;
      const fmt = document.getElementById('copy-format')?.value || 'text';
      ta.value = fmt === 'json' ? JSON.stringify(buildPayload(), null, 2) : buildTextSummary();
    }

    function updateDrawerStatus(drawer) {
      const kind = drawer.dataset.targetKind;
      const id = drawer.dataset.targetId;
      const statusEl = drawer.querySelector('[data-xml-status]');
      if (!statusEl) return;
      const store = kind === 'system' ? state.system_mei_edits : state.measure_mei_edits;
      const hasEdited = hasOwn(store, id);
      let overlapNote = '';
      if (kind === 'system') {
        const sec = drawer.closest('.system-block');
        const editedBars = sec
          ? [...sec.querySelectorAll('.bar-card')]
              .filter((c) => hasOwn(state.measure_mei_edits, c.dataset.barId))
              .map((c) => 'm.' + c.dataset.measureN)
          : [];
        if (editedBars.length) {
          overlapNote = '⚠ overlaps bar edit(s): ' + editedBars.join(', ');
        }
      } else {
        const card = drawer.closest('.bar-card');
        if (card && hasOwn(state.system_mei_edits, card.dataset.system)) {
          overlapNote = '⚠ overlaps System ' + card.dataset.system + ' edit';
        }
      }
      const editing = !drawer.querySelector('[data-mei-editor]')?.classList.contains('is-hidden');
      const v = hasEdited ? validateMeiFragment(store[id]) : null;
      const message = v ? (v.ok ? 'Modified · XML valid ✓' : 'XML error: ' + v.error) : '';
      const warning = (hasEdited || editing) ? overlapNote : '';
      statusEl.textContent = [message, warning].filter(Boolean).join(' · ');
      statusEl.className = 'xml-status' + (warning || v?.ok === false ? ' err' : v ? ' ok' : '');
    }

    function refreshStats() {
      const s = computeStats();
      const setText = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
      };
      setText('stat-sys', 'Sys: ' + s.sys_graded + '/' + s.total_systems +
        (s.sys_minor || s.sys_major ? ' (' + s.sys_minor + ' Min, ' + s.sys_major + ' Maj)' : ''));
      setText('stat-graded', 'Bars: ' + s.graded + '/' + s.total);
      setText('stat-pass', 'Pass: ' + s.pass);
      setText('stat-minor', 'Minor: ' + s.minor);
      setText('stat-major', 'Major: ' + s.major);
      setText('stat-acc', 'Exact: ' + s.exact + ' · Ok: ' + s.ok);
      if (s.issues) setText('stat-acc', 'Exact: ' + s.exact + ' · Ok: ' + s.ok + ' · Open: ' + s.issues);
      const edPill = document.getElementById('stat-edits');
      if (edPill) {
        edPill.textContent = 'MEI Edits: ' + s.mei_edits + (s.overlapping_mei_edits ? ' (⚠ overlap)' : '');
        edPill.classList.toggle('is-hidden', s.mei_edits === 0);
      }
      const zPill = document.getElementById('stat-zones');
      if (zPill) {
        zPill.textContent = 'Zones: ' + s.zone_edits + ' edited';
        zPill.classList.toggle('is-hidden', s.zone_edits === 0);
      }
      for (const drawer of document.querySelectorAll('.code-drawer')) {
        updateDrawerStatus(drawer);
      }
      for (const sec of document.querySelectorAll('.system-block')) {
        const sysEdited = hasOwn(state.system_mei_edits, sec.dataset.system);
        const cards = [...sec.querySelectorAll('.bar-card')];
        setStaleSvg(sec, sysEdited || cards.some((card) => hasOwn(state.measure_mei_edits, card.dataset.barId)));
        for (const card of cards) {
          setStaleSvg(card, sysEdited || hasOwn(state.measure_mei_edits, card.dataset.barId));
        }
        const conflict = state.system_grades[sec.dataset.system]?.grade === 'pass' &&
          cards.some((card) => state.grades[card.dataset.barId]?.grade === 'major');
        sec.querySelector('[data-sys-conflict-badge]')?.classList.toggle('is-hidden', !conflict);
      }
      if (audioRuntime.run) updateAudioControlsUi();
      refreshExportBox();
    }

    function setStaleSvg(item, stale) {
      const pane = item.querySelector('.pane-edited');
      pane?.classList.toggle('is-stale', stale);
      pane?.querySelector('[data-stale-svg-badge]')?.classList.toggle('is-hidden', !stale);
    }

    async function copyTextToClipboard(text, statusEl, okMsg) {
      let ok = false;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(text);
          ok = true;
        } catch {}
      }
      if (!ok) {
        const tmp = document.createElement('textarea');
        tmp.value = text;
        document.body.appendChild(tmp);
        tmp.select();
        try { ok = document.execCommand('copy'); } catch { ok = false; }
        document.body.removeChild(tmp);
      }
      if (statusEl) {
        statusEl.textContent = ok ? okMsg : 'Select and press Ctrl+C';
        setTimeout(() => {
          if (statusEl.textContent === okMsg) statusEl.textContent = '';
        }, 2200);
      }
      return ok;
    }

    async function copyExport(format) {
      const fmtSelect = document.getElementById('copy-format');
      const panel = document.getElementById('export-panel');
      if (panel && !panel.open) panel.open = true;
      if (format && fmtSelect) fmtSelect.value = format;
      refreshExportBox();
      const ta = document.getElementById('export-text');
      const label = (fmtSelect?.value === 'json') ? 'JSON' : 'Text';
      const ok = await copyTextToClipboard(ta.value, document.getElementById('copy-status'), 'Copied ' + label + '!');
      if (!ok && ta) {
        ta.focus();
        ta.select();
      }
    }

    /* ---------- Code Drawer Wiring (Syntax Highlight + Full-Element ID Linker + Live MEI Editor) ---------- */
    function getCurrentMei(kind, id) {
      if (kind === 'system') {
        return hasOwn(state.system_mei_edits, id) ? state.system_mei_edits[id] : (ORIG_MEI.systems[id] || '');
      }
      return hasOwn(state.measure_mei_edits, id) ? state.measure_mei_edits[id] : (ORIG_MEI.measures[id] || '');
    }
    function getOrigMei(kind, id) {
      return kind === 'system' ? (ORIG_MEI.systems[id] || '') : (ORIG_MEI.measures[id] || '');
    }

    function setMeiEdit(kind, id, text) {
      const store = state[MEI_EDIT_KEYS[kind]];
      const orig = ORIG_MEI[kind][id] ?? '';
      if (text === orig) {
        delete store[id];
        delete state.mei_edit_baselines[kind][id];
        state.legacy_mei_edit_targets[kind] = state.legacy_mei_edit_targets[kind].filter((target) => target !== id);
      } else {
        store[id] = text;
        state.mei_edit_baselines[kind][id] = hashMeiText(orig);
      }
    }

    function renderCodeDrawer(drawer, forceHighlight = false) {
      const kind = drawer.dataset.targetKind;
      const id = drawer.dataset.targetId;
      const store = kind === 'system' ? state.system_mei_edits : state.measure_mei_edits;
      const cur = getCurrentMei(kind, id);
      const isEdited = hasOwn(store, id);

      const view = drawer.querySelector('[data-mei-view]');
      const editor = drawer.querySelector('[data-mei-editor]');
      const resetBtn = drawer.querySelector('[data-action="reset-mei"]');

      if (forceHighlight || drawer.dataset.meiRendered === '1') {
        view.innerHTML = highlightMeiXml(cur);
        drawer.dataset.meiRendered = '1';
      } else {
        view.textContent = cur;
      }
      if (editor.value !== cur) editor.value = cur;
      resetBtn.classList.toggle('is-hidden', !isEdited);
      updateDrawerStatus(drawer);

      if (kind === 'system') {
        const sec = drawer.closest('.system-block');
        const badge = sec?.querySelector('[data-sys-edited-badge]');
        if (badge) badge.classList.toggle('is-hidden', !isEdited);
      } else {
        const card = drawer.closest('.bar-card');
        const badge = card?.querySelector('[data-edited-badge]');
        if (badge) badge.classList.toggle('is-hidden', !isEdited);
      }
    }

    function scrollElementIntoContainer(container, target) {
      if (!container || !target) return;
      if (typeof container.getBoundingClientRect === 'function' && typeof target.getBoundingClientRect === 'function') {
        const cRect = container.getBoundingClientRect();
        const tRect = target.getBoundingClientRect();
        if (cRect.height > 0 && (tRect.top < cRect.top + 8 || tRect.bottom > cRect.bottom - 8)) {
          container.scrollTop += (tRect.top - cRect.top) - Math.max(18, Math.floor(cRect.height * 0.25));
        }
      } else if (typeof target.scrollIntoView === 'function') {
        target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      }
    }

    function jumpTextareaToId(editor, refId) {
      if (!editor || editor.classList.contains('is-hidden') || !refId) return false;
      const text = editor.value || '';
      const escaped = refId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const hit = new RegExp('xml:id\\s*=\\s*(["\'])' + escaped + '\\1').exec(text) ||
        new RegExp('#' + escaped + '(?![\\w.-])').exec(text);
      if (!hit) return false;
      const idx = hit.index;
      const rect = editor.getBoundingClientRect?.();
      if (!rect || !(rect.bottom <= 0 || rect.top >= globalThis.innerHeight)) {
        editor.focus?.({ preventScroll: true });
      }
      if (typeof editor.setSelectionRange === 'function') {
        editor.setSelectionRange(idx, idx + hit[0].length);
      }
      const lineIdx = text.slice(0, idx).split('\n').length - 1;
      const totalLines = Math.max(1, text.split('\n').length);
      if (typeof editor.scrollHeight === 'number' && editor.scrollHeight > 0) {
        editor.scrollTop = Math.max(0, Math.round((lineIdx / totalLines) * editor.scrollHeight) - 60);
      }
      return true;
    }

    function highlightRefInDrawer(drawer, refId, { scroll = true, focusEditor = false } = {}) {
      if (!drawer || !refId) return [];
      if (drawer.dataset.meiRendered !== '1') renderCodeDrawer(drawer, true);
      const esc = cssEscape(refId);
      const elMatches = [...drawer.querySelectorAll('.x-el[data-mei-id="' + esc + '"]')];
      const refMatches = [...drawer.querySelectorAll('.mei-id-ref[data-ref="' + esc + '"]')];
      for (const el of elMatches) el.classList.add('xml-el-selected');
      for (const el of refMatches) el.classList.add('id-hl');
      const primary = elMatches[0] || refMatches[0];
      if (scroll && primary) {
        const view = drawer.querySelector('[data-mei-view]');
        scrollElementIntoContainer(view, primary);
      }
      if (focusEditor) {
        const editor = drawer.querySelector('[data-mei-editor]');
        jumpTextareaToId(editor, refId);
      }
      return [...elMatches, ...refMatches];
    }

    /* ---------- Cross-Pane Selection & Hover Sync (Verovio SVG <-> MEI XML <-> Facsimile Zones) ---------- */
    function inferMeasureIdForMeiId(meiId, hintDrawer) {
      if (!meiId) return null;
      if (hasOwn(MEASURE_INFO, meiId)) return meiId;
      // Check SVG DOM first
      const svgHit = document.querySelector('.verovio-svg [data-mei-id="' + cssEscape(meiId) + '"]');
      if (svgHit) {
        const measG = svgHit.closest('g.measure[data-mei-id]');
        if (measG) return measG.getAttribute('data-mei-id');
      }
      // Check hint drawer context
      if (hintDrawer) {
        if (hintDrawer.dataset.targetKind === 'measure') return hintDrawer.dataset.targetId;
        const hitEl = hintDrawer.querySelector('.x-el[data-mei-id="' + cssEscape(meiId) + '"]');
        if (hitEl) {
          let p = hitEl.parentElement;
          while (p && p !== hintDrawer) {
            if (p.classList?.contains('x-el') && hasOwn(MEASURE_INFO, p.dataset.meiId)) {
              return p.dataset.meiId;
            }
            p = p.parentElement;
          }
        }
      }
      // Fallback scan over measure XML strings
      const needle1 = 'xml:id="' + meiId + '"';
      const needle2 = "xml:id='" + meiId + "'";
      for (const mid of Object.keys(ORIG_MEI.measures)) {
        const cur = getCurrentMei('measure', mid);
        if (cur.includes(needle1) || cur.includes(needle2)) return mid;
      }
      return null;
    }

    function clearTrackedClasses(list, classes) {
      for (const el of list) {
        for (const cls of classes) el.classList.remove(cls);
      }
      list.length = 0;
    }

    function applyHover(meiId, measureId, zoneId) {
      const effMeasure = measureId || (meiId ? inferMeasureIdForMeiId(meiId) : null);
      const effZone = zoneId || (effMeasure ? getEffectiveFacsZoneForMeasure(effMeasure) : '');
      if (ui.hoveredId === (meiId || null) && ui.hoveredMeasureId === (effMeasure || null) && ui.hoveredZoneId === (effZone || null)) {
        return;
      }
      clearTrackedClasses(ui.hoverEls, ['vrv-hover', 'vrv-measure-hover', 'xml-el-hover', 'zone-hover']);
      ui.hoveredId = meiId || null;
      ui.hoveredMeasureId = effMeasure || null;
      ui.hoveredZoneId = effZone || null;

      if (meiId) {
        const esc = cssEscape(meiId);
        for (const el of document.querySelectorAll('.verovio-svg [data-mei-id="' + esc + '"]')) {
          if (!el.classList.contains('measure')) {
            el.classList.add('vrv-hover');
            ui.hoverEls.push(el);
          }
        }
        for (const el of document.querySelectorAll('.code-drawer[data-mei-rendered="1"] .x-el[data-mei-id="' + esc + '"]')) {
          el.classList.add('xml-el-hover');
          ui.hoverEls.push(el);
        }
      }
      if (effMeasure) {
        const mEsc = cssEscape(effMeasure);
        for (const el of document.querySelectorAll('.verovio-svg g.measure[data-mei-id="' + mEsc + '"]')) {
          el.classList.add('vrv-measure-hover');
          ui.hoverEls.push(el);
        }
      }
      if (effZone) {
        const zEsc = cssEscape(effZone);
        for (const el of document.querySelectorAll('.facs-zones-svg g.facs-zone[data-zone-id="' + zEsc + '"]')) {
          el.classList.add('zone-hover');
          ui.hoverEls.push(el);
        }
      }
      updateInspectorBar();
    }

    function clearPinnedSelection() {
      clearTrackedClasses(ui.selectedEls, ['vrv-selected', 'vrv-measure-selected', 'xml-el-selected', 'id-hl', 'zone-selected']);
      ui.pinnedId = null;
      ui.pinnedMeasureId = null;
      ui.selectedZoneId = null;
      ui.drawMode = false;
      renderAllZoneOverlays();
      updateInspectorBar();
    }

    function pinSelection(meiId, { measureId = null, zoneId = null, sourceDrawer = null, scrollXml = true, focusEditor = true } = {}) {
      clearTrackedClasses(ui.selectedEls, ['vrv-selected', 'vrv-measure-selected', 'xml-el-selected', 'id-hl', 'zone-selected']);

      // If user clicked a zone ID (e.g. `facs="#zone_..."`), resolve to that zone + its linked measure
      let effZone = zoneId || '';
      let effMei = meiId || null;
      if (effMei && !effZone && getZoneById(effMei)) {
        effZone = effMei;
        const linked = getLinkedMeasuresForZone(effZone);
        effMei = linked[0] || null;
      }

      const effMeasure = measureId || (effMei ? inferMeasureIdForMeiId(effMei, sourceDrawer) : null);
      if (!effZone && effMeasure) {
        effZone = getEffectiveFacsZoneForMeasure(effMeasure);
      }

      ui.pinnedId = effMei;
      ui.pinnedMeasureId = effMeasure;
      ui.selectedZoneId = effZone || null;

      if (effMei) {
        const esc = cssEscape(effMei);
        for (const el of document.querySelectorAll('.verovio-svg [data-mei-id="' + esc + '"]')) {
          if (!el.classList.contains('measure')) {
            el.classList.add('vrv-selected');
            ui.selectedEls.push(el);
          }
        }
      }
      if (effMeasure) {
        const mEsc = cssEscape(effMeasure);
        for (const el of document.querySelectorAll('.verovio-svg g.measure[data-mei-id="' + mEsc + '"]')) {
          el.classList.add('vrv-measure-selected');
          ui.selectedEls.push(el);
        }
      }

      // Highlight matching XML in relevant drawers (bar drawer + system drawer)
      const targetRef = effMei || effZone;
      if (targetRef) {
        const targetDrawers = new Set();
        if (sourceDrawer) targetDrawers.add(sourceDrawer);
        if (effMeasure) {
          const card = document.querySelector('.bar-card[data-bar-id="' + cssEscape(effMeasure) + '"]');
          const barDrawer = card?.querySelector('.code-drawer');
          if (barDrawer) targetDrawers.add(barDrawer);
          const sysNo = card?.dataset.system || (hasOwn(MEASURE_INFO, effMeasure) ? String(MEASURE_INFO[effMeasure].system) : '');
          if (sysNo) {
            const sysDrawer = document.querySelector('.system-block[data-system="' + cssEscape(sysNo) + '"] > .system-workspace .sys-code-drawer');
            if (sysDrawer) targetDrawers.add(sysDrawer);
          }
        }
        for (const dr of targetDrawers) {
          const hits = highlightRefInDrawer(dr, targetRef, {
            scroll: scrollXml,
            focusEditor: focusEditor && dr !== sourceDrawer,
          });
          for (const h of hits) ui.selectedEls.push(h);
        }
      }

      renderAllZoneOverlays();
      if (effZone) {
        const zEsc = cssEscape(effZone);
        for (const el of document.querySelectorAll('.facs-zones-svg g.facs-zone[data-zone-id="' + zEsc + '"]')) {
          el.classList.add('zone-selected');
          ui.selectedEls.push(el);
        }
      }
      updateInspectorBar();
    }

    /* ---------- Interactive Verovio SVG Decoration & Lazy Measure Cloning ---------- */
    function decorateVerovioSvg(svg) {
      if (!svg || typeof document.createElementNS !== 'function') return;
      for (const mG of svg.querySelectorAll('g.measure[data-mei-id]')) {
        if (mG.querySelector(':scope > rect.vrv-measure-box')) continue;
        let box = null;
        try {
          const staves = [...mG.querySelectorAll(':scope > g.staff')];
          if (staves.length && typeof staves[0].getBBox === 'function') {
            const boxes = staves.map((s) => s.getBBox()).filter((b) => b && b.width > 0 && b.height > 0);
            if (boxes.length) {
              const left = Math.min(...boxes.map((b) => b.x));
              const top = Math.min(...boxes.map((b) => b.y));
              const right = Math.max(...boxes.map((b) => b.x + b.width));
              const bottom = Math.max(...boxes.map((b) => b.y + b.height));
              box = { x: left, y: top, width: right - left, height: bottom - top };
            }
          }
          if (!box && typeof mG.getBBox === 'function') {
            box = mG.getBBox();
          }
        } catch {}
        if (box && box.width > 0 && box.height > 0) {
          const rect = svgEl('rect', {
            x: box.x,
            y: box.y,
            width: box.width,
            height: box.height,
            class: 'vrv-measure-box',
          });
          if (typeof mG.prepend === 'function') mG.prepend(rect);
        }
      }
    }

    function findMeiHitInSvg(target, rootSvg) {
      let node = target;
      while (node && node !== rootSvg) {
        const mid = node.getAttribute?.('data-mei-id') || node.dataset?.meiId;
        if (mid) {
          const measG = node.closest?.('g.measure[data-mei-id]');
          const measureId = measG ? (measG.getAttribute('data-mei-id') || measG.dataset?.meiId) : (node.classList?.contains('measure') ? mid : null);
          return { id: mid, measureId };
        }
        node = node.parentElement;
      }
      return null;
    }

    function bindVerovioSvg(svg) {
      if (!svg || svg.dataset.vrvBound === '1') return;
      svg.dataset.vrvBound = '1';
      decorateVerovioSvg(svg);

      svg.addEventListener('mouseover', (e) => {
        const hit = findMeiHitInSvg(e.target, svg);
        if (!hit) {
          applyHover(null, null, null);
          return;
        }
        applyHover(hit.id, hit.measureId, null);
      });

      svg.addEventListener('mouseleave', () => {
        applyHover(null, null, null);
      });

      svg.addEventListener('click', (e) => {
        const hit = findMeiHitInSvg(e.target, svg);
        if (!hit) return;
        pinSelection(hit.id, { measureId: hit.measureId, scrollXml: true, focusEditor: true });
        const card = svg.closest('.bar-card');
        const item = card || svg.closest('.system-block');
        const status = document.getElementById('sync-status');
        if (status && item) {
          const checkTarget = card
            ? (hasOwn(state.measure_mei_edits, card.dataset.barId)
              ? getCurrentMei('measure', card.dataset.barId)
              : (hasOwn(state.system_mei_edits, card.dataset.system) ? getCurrentMei('system', card.dataset.system) : null))
            : (hasOwn(state.system_mei_edits, item.dataset.system)
              ? getCurrentMei('system', item.dataset.system)
              : (hit.measureId && hasOwn(state.measure_mei_edits, hit.measureId) ? getCurrentMei('measure', hit.measureId) : null));
          if (checkTarget !== null) {
            const escaped = hit.id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            const idPresent = new RegExp('xml:id\\s*=\\s*(["\'])' + escaped + '\\1').test(checkTarget);
            if (!idPresent) {
              const notice = '#' + hit.id + ' not found in edited XML — SVG is pre-edit';
              status.textContent = notice;
              setTimeout(() => {
                if (status.textContent === notice) updateInspectorBar();
              }, 2400);
            }
          }
        }
      });
    }

    function mountBarSvg(host) {
      if (!host || host.dataset.vrvMounted === '1' || typeof document.createElementNS !== 'function') return;
      const mid = host.dataset.vrvMeasureId;
      const sysNo = host.dataset.system;
      const vb = host.dataset.viewbox;
      if (!mid || !sysNo || !vb) return;
      const sysSvg = document.querySelector('.verovio-svg[data-vrv-kind="system"][data-system="' + cssEscape(sysNo) + '"]');
      if (!sysSvg) return;
      const sysPm = sysSvg.querySelector('g.page-margin');
      const sysG = sysSvg.querySelector('g.system');
      const measG = sysSvg.querySelector('g.measure[data-mei-id="' + cssEscape(mid) + '"]');
      if (!sysG || !measG) return;

      const vbNums = vb.split(/\s+/).map(Number);
      const vw = vbNums[2] || 4000;
      const vh = vbNums[3] || 3000;
      const barSvg = svgEl('svg', {
        class: 'verovio-svg',
        'data-vrv-kind': 'measure',
        'data-system': sysNo,
        'data-measure-id': mid,
        viewBox: vb,
        width: (vw / 10).toFixed(1),
        height: (vh / 10).toFixed(1),
      });
      const pmClone = svgEl('g', {
        class: 'page-margin',
        ...(sysPm && sysPm.getAttribute('transform') ? { transform: sysPm.getAttribute('transform') } : {}),
      });
      const gWrap = svgEl('g', { class: 'system' });
      // Include direct AND nested cross-bar spanning controls (ties/slurs/syl connectors under g.verse)
      // from sibling measures in the same system, preserving any inherited ancestor transform chain
      // and clipped cleanly by the bar SVG's viewBox + overflow:hidden.
      for (const sibMeas of sysG.querySelectorAll(':scope > g.measure')) {
        if (sibMeas === measG) continue;
        for (const ctrl of sibMeas.querySelectorAll('g.tie, g.slur, g.syl')) {
          const transforms = [];
          for (let anc = ctrl.parentElement; anc && anc !== sysG; anc = anc.parentElement) {
            const tr = anc.getAttribute?.('transform');
            if (tr) transforms.unshift(tr);
          }
          const cloned = ctrl.cloneNode(true);
          if (transforms.length) {
            const wrapper = svgEl('g', { transform: transforms.join(' ') });
            wrapper.appendChild(cloned);
            gWrap.appendChild(wrapper);
          } else {
            gWrap.appendChild(cloned);
          }
        }
      }
      const measClone = measG.cloneNode(true);
      const transientSvgClasses = [
        'vrv-playing', 'vrv-measure-playing', 'vrv-hover', 'vrv-selected',
        'vrv-measure-hover', 'vrv-measure-selected',
      ];
      for (const cls of transientSvgClasses) {
        measClone.classList?.remove(cls);
        for (const el of (measClone.querySelectorAll?.('.' + cls) || [])) {
          el.classList?.remove(cls);
        }
      }
      gWrap.appendChild(measClone);
      for (const ch of sysG.children) {
        const clsList = (ch.getAttribute('class') || '').split(/\s+/);
        if (clsList.some((c) => SYSTEM_CONTROL_CLASSES.has(c))) {
          gWrap.appendChild(ch.cloneNode(true));
        }
      }
      pmClone.appendChild(gWrap);
      barSvg.appendChild(pmClone);
      host.replaceChildren(barSvg);
      host.dataset.vrvMounted = '1';
      bindVerovioSvg(barSvg);
      if (audioRuntime.run) resyncPlayingHighlights();
    }

    for (const sysSvg of document.querySelectorAll('.verovio-svg[data-vrv-kind="system"]')) {
      bindVerovioSvg(sysSvg);
    }

    const barSvgObserver = ('IntersectionObserver' in globalThis)
      ? new IntersectionObserver((entries) => {
          for (const entry of entries) {
            if (entry.isIntersecting) {
              mountBarSvg(entry.target);
              barSvgObserver.unobserve(entry.target);
            }
          }
        }, { rootMargin: '300px 0px' })
      : null;

    for (const host of document.querySelectorAll('.vrv-measure-host')) {
      if (barSvgObserver) barSvgObserver.observe(host);
      else mountBarSvg(host);
    }

    /* ---------- Facsimile Zone Overlay Rendering & Pointer-Event Editor ---------- */
    function populateZoneMeasureDropdown() {
      const sel = document.getElementById('zone-measure-select');
      if (!sel || typeof document.createElement !== 'function') return;
      const opts = [Object.assign(document.createElement('option'), { value: '', textContent: '(unlinked)' })];
      for (const mid of Object.keys(MEASURE_INFO)) {
        const info = MEASURE_INFO[mid];
        const opt = document.createElement('option');
        opt.value = mid;
        opt.textContent = 'm.' + (info.measure_n || '?') + ' (Sys ' + (info.system || '?') + ' · ' + mid + ')';
        opts.push(opt);
      }
      if (typeof sel.replaceChildren === 'function') sel.replaceChildren(...opts);
    }

    function parseCropBox(svg) {
      const stage = svg.closest('.facs-stage');
      const raw = stage?.dataset?.cropBox || '';
      const nums = raw.split(',').map(Number);
      if (nums.length === 4 && nums.every(Number.isFinite)) {
        return { x1: nums[0], y1: nums[1], x2: nums[2], y2: nums[3] };
      }
      return { x1: 0, y1: 0, x2: SURFACE_BOUNDS.width || 1, y2: SURFACE_BOUNDS.height || 1 };
    }

    function rectsIntersect(z, box) {
      return z.lrx > box.x1 && z.ulx < box.x2 && z.lry > box.y1 && z.uly < box.y2;
    }

    function renderZoneOverlay(svg, activeZones) {
      if (!svg || typeof document.createElementNS !== 'function') return;
      svg.classList.toggle('draw-mode', prefs.zones === 'edit' && ui.drawMode);
      const scope = svg.dataset.facsScope || 'system';
      const sysNo = Number(svg.dataset.system) || 0;
      const crop = parseCropBox(svg);
      const vbW = Math.max(1, crop.x2 - crop.x1);
      const svgWidth = svg.getBoundingClientRect?.().width || 0;
      const scale = vbW / (svgWidth > 0 ? svgWidth : 1000);
      const handleSize = 12 * scale;
      const hitSize = 18 * scale;
      const labelSize = Math.max(24, Math.round(vbW / 75));

      const visible = activeZones.filter((z) => {
        if (scope === 'page') return true;
        return z.system === sysNo || rectsIntersect(z, crop);
      });

      const frag = [];
      let selectedGroup;
      for (const z of visible) {
        const isSel = ui.selectedZoneId === z.zone_id;
        const isHov = ui.hoveredZoneId === z.zone_id;
        const cls = ['facs-zone'];
        if (!z.measure_id) cls.push('is-unlinked');
        if (z.isEdited) cls.push('is-edited');
        if (isHov) cls.push('zone-hover');
        if (isSel) cls.push('zone-selected');

        const g = svgEl('g', {
          class: cls.join(' '),
          'data-zone-id': z.zone_id,
          ...(z.measure_id ? { 'data-measure-id': z.measure_id } : {}),
        });
        const w = Math.max(1, z.lrx - z.ulx);
        const h = Math.max(1, z.lry - z.uly);
        g.appendChild(svgEl('rect', {
          class: 'facs-zone-rect',
          x: z.ulx,
          y: z.uly,
          width: w,
          height: h,
        }));
        const lbl = svgEl('text', {
          class: 'facs-zone-label',
          x: z.ulx + Math.round(labelSize * 0.35),
          y: z.uly + Math.round(labelSize * 1.05),
          style: 'font-size:' + labelSize + 'px',
        });
        lbl.textContent = z.measure_n ? 'm.' + z.measure_n : z.zone_id.slice(0, 12);
        g.appendChild(lbl);

        if (isSel && prefs.zones === 'edit') {
          const mx = z.ulx + w / 2;
          const my = z.uly + h / 2;
          const handles = [
            ['nw', z.ulx, z.uly],
            ['n', mx, z.uly],
            ['ne', z.lrx, z.uly],
            ['e', z.lrx, my],
            ['se', z.lrx, z.lry],
            ['s', mx, z.lry],
            ['sw', z.ulx, z.lry],
            ['w', z.ulx, my],
          ];
          for (const [hName, hx, hy] of handles) {
            for (const [className, size] of [['facs-handle', handleSize], ['facs-handle facs-handle-hit', hitSize]]) {
              g.appendChild(svgEl('rect', {
                class: className,
                'data-handle': hName,
                'data-zone-id': z.zone_id,
                x: hx - size / 2,
                y: hy - size / 2,
                width: size,
                height: size,
              }));
            }
          }
        }
        if (isSel) selectedGroup = g;
        else frag.push(g);
      }
      if (selectedGroup) frag.push(selectedGroup);
      if (typeof svg.replaceChildren === 'function') svg.replaceChildren(...frag);
    }

    function renderAllZoneOverlays() {
      const svgs = document.querySelectorAll('.facs-zones-svg');
      if (!svgs.length) return;
      const activeZones = getActiveZones();
      for (const svg of svgs) {
        renderZoneOverlay(svg, activeZones);
      }
      if (audioRuntime.run) resyncPlayingHighlights();
    }

    function eventToSvgPoint(svg, e) {
      const { clientX, clientY } = e;
      if (!Number.isFinite(clientX) || !Number.isFinite(clientY)) {
        return { x: e.offsetX ?? 0, y: e.offsetY ?? 0 };
      }
      if (typeof svg.createSVGPoint === 'function' && typeof svg.getScreenCTM === 'function') {
        const ctm = svg.getScreenCTM();
        if (ctm) {
          const pt = svg.createSVGPoint();
          pt.x = clientX;
          pt.y = clientY;
          const res = pt.matrixTransform(ctm.inverse());
          return { x: res.x, y: res.y };
        }
      }
      const rect = svg.getBoundingClientRect ? svg.getBoundingClientRect() : { left: 0, top: 0, width: 1, height: 1 };
      const crop = parseCropBox(svg);
      const rx = (clientX - rect.left) / Math.max(1, rect.width);
      const ry = (clientY - rect.top) / Math.max(1, rect.height);
      return {
        x: crop.x1 + rx * (crop.x2 - crop.x1),
        y: crop.y1 + ry * (crop.y2 - crop.y1),
      };
    }

    function bindZoneOverlay(svg) {
      if (!svg || svg.dataset.zoneBound === '1') return;
      svg.dataset.zoneBound = '1';

      let drag = null;

      svg.addEventListener('mouseover', (e) => {
        if (drag) return;
        const zG = e.target.closest?.('g.facs-zone[data-zone-id]');
        if (!zG) {
          applyHover(null, null, null);
          return;
        }
        const zid = zG.getAttribute('data-zone-id');
        const mid = zG.getAttribute('data-measure-id') || null;
        applyHover(mid, mid, zid);
      });

      svg.addEventListener('mouseleave', () => {
        if (!drag) applyHover(null, null, null);
      });

      function cancelDrag() {
        if (!drag) return;
        drag.preview?.remove();
        if (svg.hasPointerCapture?.(drag.pointerId)) svg.releasePointerCapture(drag.pointerId);
        drag = null;
        ui.cancelZoneDrag = null;
      }

      svg.addEventListener('pointerdown', (e) => {
        if (ui.cancelZoneDrag || (e.button !== undefined && e.button !== 0)) return;
        const pt = eventToSvgPoint(svg, e);

        if (prefs.zones === 'edit' && ui.drawMode) {
          e.preventDefault();
          const preview = svgEl('rect', {
            class: 'facs-draw-preview',
            x: Math.round(pt.x),
            y: Math.round(pt.y),
            width: 1,
            height: 1,
          });
          svg.appendChild(preview);
          drag = {
            mode: 'draw',
            pointerId: e.pointerId,
            startPt: pt,
            preview,
            systemHint: Number(svg.dataset.system) || 0,
          };
          ui.cancelZoneDrag = cancelDrag;
          svg.setPointerCapture?.(e.pointerId);
          return;
        }

        const handleEl = e.target.closest?.('.facs-handle[data-handle]');
        const zoneG = e.target.closest?.('g.facs-zone[data-zone-id]');
        if (!zoneG) return;

        const zid = zoneG.getAttribute('data-zone-id');
        const mid = zoneG.getAttribute('data-measure-id') || null;
        const wasAlreadySelected = ui.selectedZoneId === zid;
        pinSelection(mid, { measureId: mid, zoneId: zid, scrollXml: true, focusEditor: false });

        if (prefs.zones !== 'edit' || (!handleEl && !wasAlreadySelected)) return;

        const curZone = getZoneById(zid);
        if (!curZone) return;
        e.preventDefault();
        drag = {
          mode: handleEl ? handleEl.getAttribute('data-handle') : 'move',
          pointerId: e.pointerId,
          zoneId: zid,
          startPt: pt,
          startClientX: e.clientX,
          startClientY: e.clientY,
          origRect: { ulx: curZone.ulx, uly: curZone.uly, lrx: curZone.lrx, lry: curZone.lry },
          activeZonesAtStart: getActiveZones(),
          baseZoneEdits: cloneZoneEditsMap(state.zone_edits),
          moved: false,
        };
        ui.cancelZoneDrag = cancelDrag;
        svg.setPointerCapture?.(e.pointerId);
      });

      const applyActiveDragFromEvent = (e) => {
        const pt = eventToSvgPoint(svg, e);
        const dx = pt.x - drag.startPt.x;
        const dy = pt.y - drag.startPt.y;
        // Recompute from drag-start snapshot so returning to delta=0 or releasing Shift cleanly reverts neighbors.
        state.zone_edits = cloneZoneEditsMap(drag.baseZoneEdits);
        const nextRect = applyZoneDrag(drag.origRect, drag.mode, dx, dy, SURFACE_BOUNDS);
        setZoneRect(drag.zoneId, nextRect);

        const snapEnabled = Boolean(e.shiftKey || document.getElementById('zone-snap-toggle')?.checked);
        if (snapEnabled && (drag.mode === 'e' || drag.mode === 'w')) {
          const snap = computeNeighborSnap(
            drag.activeZonesAtStart,
            drag.zoneId,
            drag.mode,
            drag.origRect,
            nextRect,
            SURFACE_BOUNDS
          );
          if (snap) {
            setZoneRect(snap.zone_id, snap.rect);
          }
        }
      };

      svg.addEventListener('pointermove', (e) => {
        if (!drag || (e.pointerId !== undefined && e.pointerId !== drag.pointerId)) return;
        const pt = eventToSvgPoint(svg, e);

        if (drag.mode === 'draw') {
          const rect = clampZoneRect({
            ulx: Math.min(drag.startPt.x, pt.x),
            uly: Math.min(drag.startPt.y, pt.y),
            lrx: Math.max(drag.startPt.x, pt.x),
            lry: Math.max(drag.startPt.y, pt.y),
          }, SURFACE_BOUNDS, 1);
          drag.preview.setAttribute('x', String(rect.ulx));
          drag.preview.setAttribute('y', String(rect.uly));
          drag.preview.setAttribute('width', String(Math.max(1, rect.lrx - rect.ulx)));
          drag.preview.setAttribute('height', String(Math.max(1, rect.lry - rect.uly)));
          drag.lastRect = rect;
          return;
        }

        if (!drag.moved) {
          const hasClientPoints = [e.clientX, e.clientY, drag.startClientX, drag.startClientY].every(Number.isFinite);
          const distance = hasClientPoints
            ? Math.hypot(e.clientX - drag.startClientX, e.clientY - drag.startClientY)
            : Math.hypot(pt.x - drag.startPt.x, pt.y - drag.startPt.y);
          if (distance < 4) return;
          pushZoneUndoSnapshot();
          drag.moved = true;
        }
        applyActiveDragFromEvent(e);
        ui.dirtySinceExport = true;
        renderAllZoneOverlays();
        updateInspectorBar();
      });

      const finishDrag = (e) => {
        if (!drag || (e.pointerId !== undefined && e.pointerId !== drag.pointerId)) return;
        svg.releasePointerCapture?.(drag.pointerId);
        if (drag.mode === 'draw') {
          drag.preview.remove();
          const r = drag.lastRect;
          if (r && (r.lrx - r.ulx) >= 20 && (r.lry - r.uly) >= 20) {
            pushZoneUndoSnapshot();
            const newId = nextCustomZoneId();
            setZoneRect(newId, r, { systemHint: drag.systemHint });
            ui.selectedZoneId = newId;
            ui.drawMode = false;
            saveState();
            refreshZoneUi();
          }
        } else if (drag.moved) {
          // Recompute with release-time modifier state (e.g., if Shift was released without further pointermove).
          if (e.type !== 'pointercancel') applyActiveDragFromEvent(e);
          saveState();
          refreshZoneUi();
        }
        drag = null;
        ui.cancelZoneDrag = null;
      };

      svg.addEventListener('pointerup', finishDrag);
      svg.addEventListener('pointercancel', finishDrag);
    }

    populateZoneMeasureDropdown();
    for (const zSvg of document.querySelectorAll('.facs-zones-svg')) {
      bindZoneOverlay(zSvg);
    }
    const fullFacsPanel = document.getElementById('full-page-facs-panel');
    fullFacsPanel?.addEventListener('toggle', () => {
      if (fullFacsPanel.open) renderAllZoneOverlays();
    });
    document.getElementById('full-facs-edit-toggle')?.addEventListener('click', () => {
      setPref('zones', prefs.zones === 'edit' ? 'view' : 'edit');
      applyPrefs(true);
    });
    for (const img of document.querySelectorAll('.facs-stage img')) {
      img.addEventListener('load', () => {
        img.closest('.facs-stage')?.querySelector('.facs-img-error')?.remove();
        renderAllZoneOverlays();
      });
      img.addEventListener('error', () => {
        const stage = img.closest('.facs-stage');
        if (!stage || stage.querySelector('.facs-img-error')) return;
        const msg = document.createElement('div');
        msg.className = 'missing facs-img-error';
        msg.textContent = 'Facsimile image failed to load: ' + (img.getAttribute('src') || '(empty src)');
        stage.prepend(msg);
      });
    }
    if (typeof globalThis.addEventListener === 'function') {
      let resizeTimer;
      globalThis.addEventListener('resize', () => {
        if (!canObserveHeight) syncTopbarHeight();
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          if (!ui.cancelZoneDrag) renderAllZoneOverlays();
        }, 100);
      });
    }

    /* ---------- Zone Inspector Controls Wiring ---------- */
    document.getElementById('sync-clear-btn')?.addEventListener('click', clearPinnedSelection);

    document.getElementById('zone-measure-select')?.addEventListener('change', (e) => {
      const zid = ui.selectedZoneId;
      if (!zid) return;
      const newMid = e.target.value || '';
      const prevZid = getEffectiveFacsZoneForMeasure(newMid);
      pushZoneUndoSnapshot();
      // Detach any measures currently pointing to this zone
      for (const oldMid of getLinkedMeasuresForZone(zid)) {
        if (oldMid !== newMid) setMeasureFacsLink(oldMid, '');
      }
      if (newMid) setMeasureFacsLink(newMid, zid);
      if (prevZid && prevZid !== zid && getLinkedMeasuresForZone(prevZid).length === 0 &&
          typeof confirm === 'function' && confirm('Delete the displaced unused zone ' + prevZid + '?')) {
        deleteZone(prevZid);
      }
      saveState();
      refreshZoneUi();
    });

    for (const [inputId, field] of [['zone-ulx', 'ulx'], ['zone-uly', 'uly'], ['zone-lrx', 'lrx'], ['zone-lry', 'lry']]) {
      document.getElementById(inputId)?.addEventListener('change', (e) => {
        const zid = ui.selectedZoneId;
        const cur = zid ? getZoneById(zid) : null;
        if (!cur) return;
        const val = Number(e.target.value);
        if (!Number.isFinite(val)) {
          updateInspectorBar();
          return;
        }
        pushZoneUndoSnapshot();
        setZoneRect(zid, {
          ulx: field === 'ulx' ? val : cur.ulx,
          uly: field === 'uly' ? val : cur.uly,
          lrx: field === 'lrx' ? val : cur.lrx,
          lry: field === 'lry' ? val : cur.lry,
        });
        saveState();
        refreshZoneUi();
      });
    }

    document.getElementById('zone-draw-btn')?.addEventListener('click', () => {
      ui.drawMode = !ui.drawMode;
      renderAllZoneOverlays();
      updateInspectorBar();
    });

    function undoZoneEdit() {
      const snap = ui.undoStack.pop();
      if (!snap) return;
      state.zone_edits = snap.zone_edits;
      state.facs_links = snap.facs_links;
      ui.selectedZoneId = snap.selectedZoneId;
      saveState();
      refreshZoneUi();
    }
    document.getElementById('zone-undo-btn')?.addEventListener('click', undoZoneEdit);

    document.getElementById('zone-reset-btn')?.addEventListener('click', () => {
      const zid = ui.selectedZoneId;
      if (!zid) return;
      pushZoneUndoSnapshot();
      delete state.zone_edits[zid];
      for (const mid of Object.keys(MEASURE_INFO)) {
        const orig = hasOwn(ORIG_FACS_LINKS, mid) ? ORIG_FACS_LINKS[mid] : '';
        if (orig === zid || (hasOwn(state.facs_links, mid) && state.facs_links[mid] === zid)) {
          delete state.facs_links[mid];
        }
      }
      if (!hasOwn(ORIG_ZONES, zid)) ui.selectedZoneId = null;
      saveState();
      refreshZoneUi();
    });

    function deleteZone(zid) {
      for (const mid of getLinkedMeasuresForZone(zid)) {
        setMeasureFacsLink(mid, '');
      }
      if (hasOwn(ORIG_ZONES, zid)) {
        state.zone_edits[zid] = { action: 'delete' };
      } else {
        delete state.zone_edits[zid];
      }
    }

    function deleteSelectedZone() {
      const zid = ui.selectedZoneId;
      if (!zid) return;
      pushZoneUndoSnapshot();
      deleteZone(zid);
      ui.selectedZoneId = null;
      saveState();
      refreshZoneUi();
    }
    document.getElementById('zone-delete-btn')?.addEventListener('click', deleteSelectedZone);

    document.getElementById('zone-reset-all-btn')?.addEventListener('click', () => {
      if (countZoneChanges() === 0) return;
      pushZoneUndoSnapshot();
      state.zone_edits = Object.create(null);
      state.facs_links = Object.create(null);
      if (ui.selectedZoneId && !hasOwn(ORIG_ZONES, ui.selectedZoneId)) ui.selectedZoneId = null;
      ui.drawMode = false;
      saveState();
      refreshZoneUi();
    });

    /* ---------- Code Drawers Initialization & Reverse Sync ---------- */
    const meiObserver = ('IntersectionObserver' in globalThis)
      ? new IntersectionObserver((entries) => {
          for (const entry of entries) {
            if (entry.isIntersecting) {
              const dr = entry.target;
              if (dr.dataset.meiRendered !== '1') renderCodeDrawer(dr, true);
              meiObserver.unobserve(dr);
            }
          }
        }, { rootMargin: '350px 0px' })
      : null;

    for (const drawer of document.querySelectorAll('.code-drawer')) {
      const kind = drawer.dataset.targetKind;
      const id = drawer.dataset.targetId;
      const view = drawer.querySelector('[data-mei-view]');
      const editor = drawer.querySelector('[data-mei-editor]');
      const editBtn = drawer.querySelector('[data-action="toggle-edit"]');
      const resetBtn = drawer.querySelector('[data-action="reset-mei"]');
      const expandBtn = drawer.querySelector('[data-action="expand-mei"]');
      const copyBtn = drawer.querySelector('[data-action="copy-mei"]');
      const statusEl = drawer.querySelector('[data-xml-status]');

      renderCodeDrawer(drawer, !meiObserver);
      if (meiObserver) meiObserver.observe(drawer);

      view?.addEventListener('mouseover', (e) => {
        const refEl = e.target.closest?.('.mei-id-ref[data-ref]');
        const xmlEl = e.target.closest?.('.x-el[data-mei-id]');
        const hitId = refEl?.dataset?.ref || xmlEl?.dataset?.meiId || null;
        if (!hitId) {
          applyHover(null, null, null);
          return;
        }
        if (getZoneById(hitId)) {
          const linked = getLinkedMeasuresForZone(hitId);
          applyHover(linked[0] || null, linked[0] || null, hitId);
        } else {
          applyHover(hitId, inferMeasureIdForMeiId(hitId, drawer), null);
        }
      });

      view?.addEventListener('mouseleave', () => {
        applyHover(null, null, null);
      });

      drawer.addEventListener('click', (e) => {
        const refEl = e.target.closest?.('[data-ref]');
        const xmlEl = !refEl ? e.target.closest?.('.x-el[data-mei-id]') : null;
        const ref = refEl?.dataset?.ref || xmlEl?.dataset?.meiId;
        if (!ref) return;
        pinSelection(ref, { sourceDrawer: drawer, scrollXml: Boolean(refEl), focusEditor: false });
      });

      editBtn.addEventListener('click', () => {
        const entering = editor.classList.contains('is-hidden');
        editor.classList.toggle('is-hidden', !entering);
        view.classList.toggle('is-hidden', entering);
        editBtn.classList.toggle('active', entering);
        editBtn.textContent = entering ? 'Done Editing' : (kind === 'system' ? 'Edit System MEI' : 'Edit MEI');
        if (entering) {
          editor.value = getCurrentMei(kind, id);
          editor.focus({ preventScroll: true });
          if (ui.pinnedId) jumpTextareaToId(editor, ui.pinnedId);
          updateDrawerStatus(drawer);
        } else {
          renderCodeDrawer(drawer, true);
          applyFilter();
        }
      });

      editor.addEventListener('input', () => {
        const val = editor.value;
        const orig = getOrigMei(kind, id);
        setMeiEdit(kind === 'system' ? 'systems' : 'measures', id, val);
        resetBtn.classList.toggle('is-hidden', val === orig);
        const badge = kind === 'system'
          ? drawer.closest('.system-block')?.querySelector('[data-sys-edited-badge]')
          : drawer.closest('.bar-card')?.querySelector('[data-edited-badge]');
        if (badge) badge.classList.toggle('is-hidden', val === orig);
        saveState();
        refreshStats();
      });

      editor.addEventListener('blur', () => {
        applyFilter();
      });

      resetBtn.addEventListener('click', () => {
        setMeiEdit(kind === 'system' ? 'systems' : 'measures', id, getOrigMei(kind, id));
        renderCodeDrawer(drawer);
        saveState();
        refreshStats();
        applyFilter();
      });

      expandBtn.addEventListener('click', () => {
        const exp = view.classList.toggle('expanded');
        editor.classList.toggle('expanded', exp);
        expandBtn.textContent = exp ? 'Collapse' : 'Expand';
      });

      copyBtn.addEventListener('click', () => {
        copyTextToClipboard(getCurrentMei(kind, id), statusEl, 'XML copied!');
      });
    }

    /* ---------- Measure Card & System Block Grading Wiring ---------- */
    const dwell = {
      bar: { id: null, lastMs: 0 },
      system: { id: null, lastMs: 0 },
      paused: false,
    };
    function reviewerName() {
      const input = document.getElementById('reviewer-name');
      const value = (input && input.value) || userPrefs.reviewer || '';
      return String(value).trim();
    }
    function currentTargetHash(isBar, id) {
      if (isBar) return (META.measure_target_hashes || {})[id] || '';
      return (META.system_target_hashes || {})[String(id)] || '';
    }
    function flushKind(kind, force) {
      const slot = dwell[kind];
      if (dwell.paused && !force) return false;
      if (document.hidden && !force) {
        slot.lastMs = Date.now();
        return false;
      }
      const now = Date.now();
      const elapsed = slot.lastMs ? (now - slot.lastMs) : 0;
      slot.lastMs = now;
      if (!slot.id || elapsed <= 0) return false;
      if (kind === 'bar') {
        if (state.grades[slot.id]) {
          const prevSec = Number(state.grades[slot.id].seconds) || 0;
          const nextSec = accumulateDwellSeconds(prevSec, elapsed);
          state.grades[slot.id].seconds = nextSec;
          return nextSec !== prevSec;
        }
        const card = document.querySelector('.bar-card[data-bar-id="' + slot.id + '"]');
        if (card) card.dataset.dwellSeconds = String(accumulateDwellSeconds(card.dataset.dwellSeconds, elapsed));
        return false;
      }
      if (state.system_grades[slot.id]) {
        const prevSec = Number(state.system_grades[slot.id].seconds) || 0;
        const nextSec = accumulateDwellSeconds(prevSec, elapsed);
        state.system_grades[slot.id].seconds = nextSec;
        return nextSec !== prevSec;
      }
      const sec = document.querySelector('.system-block[data-system="' + slot.id + '"]');
      if (sec) sec.dataset.dwellSeconds = String(accumulateDwellSeconds(sec.dataset.dwellSeconds, elapsed));
      return false;
    }
    function flushDwell(force) {
      const barChanged = flushKind('bar', force);
      const sysChanged = flushKind('system', force);
      return barChanged || sysChanged;
    }
    function startDwell(item) {
      flushDwell();
      dwell.bar.id = null;
      dwell.system.id = null;
      if (!item) return;
      const now = dwell.paused ? 0 : Date.now();
      if (item.classList.contains('bar-card')) {
        dwell.bar.id = item.dataset.barId;
        dwell.bar.lastMs = now;
      } else {
        dwell.system.id = item.dataset.system;
        dwell.system.lastMs = now;
      }
    }
    function pauseDwell() {
      if (dwell.paused) {
        dwell.bar.lastMs = 0;
        dwell.system.lastMs = 0;
        return;
      }
      flushDwell(true);
      dwell.bar.lastMs = 0;
      dwell.system.lastMs = 0;
      dwell.paused = true;
    }
    function resumeDwell() {
      if (document.hidden) return;
      if (typeof document.hasFocus === 'function' && !document.hasFocus()) return;
      dwell.paused = false;
      const now = Date.now();
      dwell.bar.lastMs = now;
      dwell.system.lastMs = now;
    }
    function decorateGradeRecord(prev, { isBar, id, grade, note, method }) {
      flushDwell();
      const host = isBar
        ? document.querySelector('.bar-card[data-bar-id="' + id + '"]')
        : document.querySelector('.system-block[data-system="' + id + '"]');
      const cardSeconds = Number((host || {}).dataset?.dwellSeconds || 0);
      const livePrev = (isBar ? state.grades[id] : state.system_grades[id]) || prev || {};
      const seconds = method === 'bulk_pass'
        ? (Number(livePrev.seconds) || 0)
        : accumulateDwellSeconds(livePrev.seconds || cardSeconds || 0, 0);
      if (host) host.dataset.dwellSeconds = '0';
      const rec = {
        ...livePrev,
        grade,
        note,
        seconds,
        graded_utc: new Date().toISOString(),
        target_sha256: currentTargetHash(isBar, id) || prev.target_sha256 || '',
        grading_method: method,
        stale: false,
      };
      const reviewer = reviewerName();
      if (reviewer) rec.reviewer = reviewer;
      if (!(grade === 'pass' && String(note || '').trim() && prev.note_resolved === true && prev.note === note)) {
        rec.note_resolved = false;
      }
      if (grade !== 'pass' || !String(note || '').trim()) rec.note_resolved = false;
      return rec;
    }
    function syncNoteResolvedUi(host, rec, isBar) {
      const wrap = host.querySelector(isBar ? '[data-note-resolved-wrap]' : '[data-sys-note-resolved-wrap]');
      const box = host.querySelector(isBar ? '[data-note-resolved]' : '[data-sys-note-resolved]');
      const note = String(rec.note ?? '');
      const show = rec.grade === 'pass' && note.trim() !== '';
      if (wrap) wrap.classList.toggle('is-hidden', !show);
      if (box) box.checked = rec.note_resolved === true;
      const badge = host.querySelector(isBar ? '[data-stale-target-badge]' : '[data-sys-stale-target-badge]');
      if (badge) badge.classList.toggle('is-hidden', rec.stale !== true);
    }
    function applyCardState(card) {
      const rec = state.grades[card.dataset.barId] || { grade: '', note: '' };
      card.dataset.grade = rec.grade || '';
      for (const btn of card.querySelectorAll('.grade-btn[data-grade]')) {
        btn.classList.toggle('active', btn.dataset.grade !== '' && btn.dataset.grade === rec.grade);
      }
      const ta = card.querySelector('.bar-note');
      const note = String(rec.note ?? '');
      if (ta && ta.value !== note) ta.value = note;
      syncNoteResolvedUi(card, rec, true);
    }

    function applySystemState(sec) {
      const rec = state.system_grades[sec.dataset.system] || { grade: '', note: '' };
      sec.dataset.sysGrade = rec.grade || '';
      for (const btn of sec.querySelectorAll('.grade-btn[data-sys-grade]')) {
        btn.classList.toggle('active', btn.dataset.sysGrade !== '' && btn.dataset.sysGrade === rec.grade);
      }
      const ta = sec.querySelector('.sys-note');
      const note = String(rec.note ?? '');
      if (ta && ta.value !== note) ta.value = note;
      syncNoteResolvedUi(sec, rec, false);
    }

    function gradeItem(item, grade) {
      const isBar = item.classList.contains('bar-card');
      const store = isBar ? state.grades : state.system_grades;
      const id = isBar ? item.dataset.barId : item.dataset.system;
      const note = item.querySelector(isBar ? '.bar-note' : '.sys-note').value;
      const location = isBar ? { measure_n: item.dataset.measureN } : { bar_range: item.dataset.barRange };
      const prev = store[id] || {};
      if (!grade && !note) delete store[id];
      else store[id] = decorateGradeRecord(
        { ...location, system: Number(item.dataset.system), ...prev },
        { isBar, id, grade, note, method: 'manual' },
      );
      if (isBar) applyCardState(item);
      else applySystemState(item);
      saveState();
      refreshStats();
      applyFilter();
    }

    function barsAreOpen(sec) {
      return prefs.scope === 'system' ? sec.classList.contains('force-bars-open') : !sec.classList.contains('force-bars-closed');
    }

    function visibleUngradedBars(sec) {
      if (sec.classList.contains('is-hidden') || !barsAreOpen(sec)) return [];
      return [...sec.querySelectorAll('.bar-card')].filter((card) =>
        !card.classList.contains('is-hidden') && !state.grades[card.dataset.barId]?.grade);
    }

    for (const card of document.querySelectorAll('.bar-card')) {
      applyCardState(card);
      for (const btn of card.querySelectorAll('.grade-btn[data-grade]')) {
        btn.addEventListener('click', () => {
          gradeItem(card, btn.dataset.grade);
        });
      }
      card.addEventListener('click', () => {
        const sec = card.closest('.system-block');
        if (prefs.scope !== 'system' && !card.classList.contains('is-hidden') &&
            !sec?.classList.contains('is-hidden') && barsAreOpen(sec)) activateItem(card);
      });
      const barResolved = card.querySelector('[data-note-resolved]');
      if (barResolved) {
        barResolved.addEventListener('change', () => {
          const id = card.dataset.barId;
          const prev = state.grades[id];
          if (!prev) return;
          state.grades[id] = { ...prev, note_resolved: barResolved.checked === true && prev.grade === 'pass' };
          saveState();
          refreshStats();
        });
      }
      const barNote = card.querySelector('.bar-note');
      barNote.addEventListener('input', (e) => {
        const id = card.dataset.barId;
        const prev = state.grades[id] || { measure_n: card.dataset.measureN, system: Number(card.dataset.system), grade: '' };
        if (!prev.grade && !e.target.value) delete state.grades[id];
        else state.grades[id] = { ...prev, note: e.target.value, note_resolved: false };
        applyCardState(card);
        saveState();
        refreshExportBox();
      });
      barNote.addEventListener('change', applyFilter);
      barNote.addEventListener('blur', applyFilter);
    }

    for (const sec of document.querySelectorAll('.system-block')) {
      const sn = sec.dataset.system;
      applySystemState(sec);

      for (const btn of sec.querySelectorAll('.grade-btn[data-sys-grade]')) {
        btn.addEventListener('click', () => {
          gradeItem(sec, btn.dataset.sysGrade);
        });
      }
      sec.addEventListener('click', () => {
        if (prefs.scope === 'system' && !sec.classList.contains('is-hidden')) activateItem(sec);
      });

      const sysResolved = sec.querySelector('[data-sys-note-resolved]');
      if (sysResolved) {
        sysResolved.addEventListener('change', () => {
          const prev = state.system_grades[sn];
          if (!prev) return;
          state.system_grades[sn] = { ...prev, note_resolved: sysResolved.checked === true && prev.grade === 'pass' };
          saveState();
          refreshStats();
        });
      }
      const sysNote = sec.querySelector('.sys-note');
      sysNote.addEventListener('input', (e) => {
        const prev = state.system_grades[sn] || { system: Number(sn), bar_range: sec.dataset.barRange, grade: '' };
        if (!prev.grade && !e.target.value) delete state.system_grades[sn];
        else state.system_grades[sn] = { ...prev, note: e.target.value, note_resolved: false };
        applySystemState(sec);
        saveState();
        refreshExportBox();
      });
      sysNote.addEventListener('change', applyFilter);
      sysNote.addEventListener('blur', applyFilter);

      sec.querySelector('[data-action="pass-all-bars"]').addEventListener('click', () => {
        const cards = visibleUngradedBars(sec);
        if (!cards.length) return;
        for (const card of cards) {
          const id = card.dataset.barId;
          const prev = state.grades[id] || { measure_n: card.dataset.measureN, system: Number(sn), note: '' };
          state.grades[id] = decorateGradeRecord(prev, {
            isBar: true, id, grade: 'pass', note: prev.note || '', method: 'bulk_pass',
          });
          state.grades[id].seconds = prev.seconds || 0;
          applyCardState(card);
        }
        saveState();
        refreshStats();
        applyFilter();
      });

      const toggleBarsBtn = sec.querySelector('[data-action="toggle-sys-bars"]');
      toggleBarsBtn.addEventListener('click', () => {
        if (prefs.scope === 'system') {
          const open = sec.classList.toggle('force-bars-open');
          toggleBarsBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        } else {
          const closed = sec.classList.toggle('force-bars-closed');
          toggleBarsBtn.setAttribute('aria-expanded', closed ? 'false' : 'true');
        }
        applyFilter();
      });
    }

    /* ---------- Filtering (Measure, System & Zone Aware) ---------- */
    function applyFilter() {
      const mode = document.getElementById('filter-select')?.value || 'all';
      const cards = [...document.querySelectorAll('.bar-card')];
      const systems = [...document.querySelectorAll('.system-block')];
      for (const card of cards) {
        const id = card.dataset.barId;
        const rec = state.grades[id] || { grade: '', note: '' };
        const g = rec.grade || '';
        const hasEditOrNote = Boolean(
          String(rec.note ?? '').trim() ||
          hasOwn(state.measure_mei_edits, id) ||
          measureHasZoneEdit(id)
        );
        let show = true;
        if (mode === 'ungraded') show = !g;
        else if (mode === 'issues') show = g === 'minor' || g === 'major';
        else if (mode === 'flagged') show = card.dataset.flagged === '1';
        else if (mode === 'position') show = card.dataset.posFlagged === '1';
        else if (mode === 'kb') show = card.dataset.kb === '1';
        else if (mode === 'events') show = card.dataset.events === '1';
        else if (mode === 'modified') show = hasEditOrNote;
        card.classList.toggle('is-hidden', !show);
      }
      for (const sec of systems) {
        const sn = sec.dataset.system;
        const rec = state.system_grades[sn] || { grade: '', note: '' };
        const g = rec.grade || '';
        const hasSysEditOrNote = Boolean(String(rec.note ?? '').trim() || hasOwn(state.system_mei_edits, sn));
        const cards = [...sec.querySelectorAll('.bar-card')];
        const childMatches = cards.some((card) => !card.classList.contains('is-hidden'));
        let show = true;
        if (mode === 'ungraded') show = !g;
        else if (mode === 'issues') show = g === 'minor' || g === 'major';
        else if (mode === 'flagged') show = sec.dataset.flagged === '1';
        else if (mode === 'position') show = sec.dataset.posFlagged === '1';
        else if (mode === 'kb') show = sec.dataset.kb === '1';
        else if (mode === 'events') show = sec.dataset.events === '1';
        else if (mode === 'modified') show = hasSysEditOrNote;
        if (mode !== 'all') {
          if (prefs.scope === 'measures') show = childMatches;
          else if (prefs.scope === 'both' || mode === 'issues' || mode === 'modified') show ||= childMatches;
        }
        sec.classList.toggle('is-hidden', !show);
        const passAll = sec.querySelector('[data-action="pass-all-bars"]');
        const ungraded = visibleUngradedBars(sec).length;
        passAll.textContent = ungraded ? '✓ Pass ' + ungraded + ' ungraded' : '✓ 0 ungraded';
        passAll.title = ungraded ? 'Grade ' + ungraded + ' visible ungraded bar(s) Pass' : 'No visible ungraded bars';
        passAll.disabled = ungraded === 0;
      }
      const visible = visibleReviewItems();
      const visibleSystems = systems.filter((sec) => !sec.classList.contains('is-hidden')).length;
      const sysCount = visibleSystems + '/' + systems.length + ' sys';
      const barCount = visible.length + '/' + cards.length + ' bars';
      const count = document.getElementById('filter-count');
      if (count) count.textContent = prefs.scope === 'system' ? sysCount : prefs.scope === 'measures' ? barCount : barCount + ' · ' + sysCount;
      const matchingCards = cards.filter((card) => !card.classList.contains('is-hidden')).length;
      const empty = prefs.scope === 'measures' ? matchingCards === 0 : visibleSystems === 0;
      document.getElementById('filter-empty-state')?.classList.toggle('is-hidden', !empty);
      if (!visible.includes(ui.activeItemEl)) activateItem(null);
    }

    function visibleReviewItems() {
      const systems = [...document.querySelectorAll('.system-block')].filter((sec) => !sec.classList.contains('is-hidden'));
      if (prefs.scope === 'system') return systems;
      return systems.filter(barsAreOpen).flatMap((sec) =>
        [...sec.querySelectorAll('.bar-card')].filter((card) => !card.classList.contains('is-hidden')));
    }

    function activateItem(item, scroll = false) {
      ui.activeItemEl?.classList.remove('is-kb-active');
      ui.activeItemEl = item;
      item?.classList.add('is-kb-active');
      startDwell(item);
      if (scroll) item?.scrollIntoView?.({ block: 'nearest' });
    }

    /* ---------- Keyboard Shortcuts (ignored while typing) ---------- */
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (audioRuntime.run) {
          stopPlayback();
          return;
        }
        clearPinnedSelection();
        return;
      }
      const target = e.target;
      if (['TEXTAREA', 'INPUT', 'SELECT'].includes(target?.tagName) || target?.isContentEditable) return;
      if (e.key === ' ' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (['BUTTON', 'A', 'SUMMARY'].includes(target?.tagName)) return;
        if (audioRuntime.run) {
          e.preventDefault();
          stopPlayback();
          return;
        }
        const activeTarget = resolveKeyboardPlayTarget();
        if (activeTarget) {
          e.preventDefault();
          playTarget(activeTarget.kind, activeTarget.targetId);
          return;
        }
      }
      if (AUDIO_DATA.hasAudio && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (e.key === '[' || e.key === ']') {
          e.preventDefault();
          const stepPct = e.key === ']' ? 10 : -10;
          setAudioSpeed((speedToPercent(audioPrefs.speed) + stepPct) / 100);
          return;
        }
        if (e.key === '\\') {
          e.preventDefault();
          setAudioSpeed(1);
          return;
        }
      }
      const k = e.key.toLowerCase();
      if (prefs.zones === 'edit' && k === 'z' && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        undoZoneEdit();
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;

      if (prefs.zones === 'edit' && ui.selectedZoneId) {
        if (k === 'delete' || k === 'backspace') {
          e.preventDefault();
          deleteSelectedZone();
          return;
        }
        const directions = { arrowleft: [-1, 0], arrowright: [1, 0], arrowup: [0, -1], arrowdown: [0, 1] };
        const direction = hasOwn(directions, k) && directions[k];
        const zone = direction && getZoneById(ui.selectedZoneId);
        if (zone) {
          e.preventDefault();
          const step = e.shiftKey ? 10 : 1;
          pushZoneUndoSnapshot();
          setZoneRect(zone.zone_id, applyZoneDrag(zone, 'move', direction[0] * step, direction[1] * step, SURFACE_BOUNDS));
          saveState();
          refreshZoneUi();
          return;
        }
      }

      if (k === 'j' || k === 'k' || k === 'u') {
        const items = visibleReviewItems();
        if (!items.length) return;
        const index = items.indexOf(ui.activeItemEl);
        if (k === 'u') {
          for (let offset = 1; offset <= items.length; offset++) {
            const item = items[(index + offset) % items.length];
            if (!(prefs.scope === 'system' ? item.dataset.sysGrade : item.dataset.grade)) {
              activateItem(item, true);
              break;
            }
          }
        } else {
          const next = index === -1 ? (k === 'k' ? items.length - 1 : 0) : index + (k === 'k' ? -1 : 1);
          if (items[next]) activateItem(items[next], true);
        }
        return;
      }
      if ((k === 'n' || /^[0-3]$/.test(k)) && ui.activeItemEl) {
        e.preventDefault();
        if (k === 'n') ui.activeItemEl.querySelector(prefs.scope === 'system' ? '.sys-note' : '.bar-note')?.focus();
        else gradeItem(ui.activeItemEl, ['', 'pass', 'minor', 'major'][Number(k)]);
        return;
      }

      const cyclePref = (key, order) => setPref(key, order[(order.indexOf(prefs[key]) + 1) % order.length]);
      if (k === 'l') cyclePref('layout', ['stacked', 'side']);
      else if (k === 'r') cyclePref('raw', ['hidden', 'shown']);
      else if (k === 's') cyclePref('scope', ['both', 'system', 'measures']);
      else if (k === 'c') cyclePref('code', ['mei', 'both', 'dsl', 'hidden']);
      else if (k === 'z') cyclePref('zones', ['off', 'view', 'edit']);
      else if (k === 'g' && POS_DATA.hasRulers) {
        positionPrefs.ruler = positionPrefs.ruler === 'on' ? 'off' : 'on';
        applyPositionUi();
        savePrefs();
        return;
      }
      else return;
      applyPrefs(true);
      applyFilter();
    });

    const filterSelect = document.getElementById('filter-select');
    filterSelect?.addEventListener('change', applyFilter);
    document.getElementById('show-all-btn')?.addEventListener('click', () => {
      filterSelect.value = 'all';
      applyFilter();
    });

    if (topbar && canObserveHeight) new ResizeObserver(syncTopbarHeight).observe(topbar);
    if (settingsBar && topbar) {
      document.getElementById('toggle-settings-btn')?.addEventListener('click', (e) => {
        syncTopbarHeight();
        const pinned = settingsBar.classList.toggle('is-pinned');
        e.currentTarget.setAttribute('aria-expanded', String(pinned));
      });
    }

    document.getElementById('copy-format')?.addEventListener('change', refreshExportBox);
    document.getElementById('copy-text-btn')?.addEventListener('click', () => copyExport('text'));
    document.getElementById('copy-json-btn')?.addEventListener('click', () => copyExport('json'));
    document.getElementById('copy-box-btn')?.addEventListener('click', () => copyExport());
    document.getElementById('select-box-btn')?.addEventListener('click', () => {
      const ta = document.getElementById('export-text');
      if (ta) {
        ta.focus();
        ta.select();
      }
    });

    function exportFilename(iso) {
      const stem = String(META.bsb_stem || 'page').replace(/[^a-zA-Z0-9._-]/g, '_');
      return stem + '_review_v3_' + iso.slice(0, 19).replace(/[-:]/g, '').replace('T', '_') + '.json';
    }

    const cliBox = document.getElementById('cli-handoff-cmd');
    function refreshCliHandoff(filename) {
      if (!cliBox) return;
      const quote = (arg) => "'" + String(arg).replace(/'/g, "'\\''") + "'";
      const mei = quote(META.edited_mei_rel || 'edited.mei');
      const html = quote(META.out_html_rel || (META.review_id || 'review') + '.html');
      const prefix = 'LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python scripts/';
      const overrides = '--zone-overrides validation/zone_overrides.json';
      const apply = prefix + 'apply_review_exports.py --review-json ' + quote(filename) + ' --mei ' + mei;
      const renderArgs = META.render_mode === 'work'
        ? '--work-mei ' + mei + ' --work-page ' + (Number(META.surface_index) || 1)
        : '--stage0-dir ' + quote(META.stage0_dir_rel || 'path/to/stage0') + ' --edited-mei ' + mei +
          (META.unit_id ? ' --unit ' + quote(META.unit_id) : ' --page ' + quote(/_(\d+)$/.exec(META.physical_bsb_stem || META.bsb_stem)?.[1] || 'PAGE'));
      const renderDefaults = Object.entries(META.defaults || {}).filter(([key, value]) => VALID_PREFS[key]?.has(value));
      const defaultArgs = renderDefaults.map(([key, value]) => ' --default-' + key + ' ' + quote(value)).join('');
      const scanArg = META.facs_image_rel ? ' --facs-image ' + quote(META.facs_image_rel) : '';
      cliBox.value = [
        apply + ' --dry-run ' + overrides,
        apply + ' --in-place ' + overrides,
        prefix + 'render_3pane_review.py ' + renderArgs + ' --out ' + html + defaultArgs + scanArg,
      ].join('\n');
    }
    refreshCliHandoff(exportFilename(new Date().toISOString()));
    document.getElementById('copy-cli-btn')?.addEventListener('click', async () => {
      if (!await copyTextToClipboard(cliBox.value, document.getElementById('copy-status'), 'Copied CLI commands!')) {
        cliBox.focus();
        cliBox.select();
      }
    });
    document.getElementById('export-btn')?.addEventListener('click', () => {
      const payload = buildPayload();
      const blob = new Blob([JSON.stringify(payload, null, 2) + '\n'], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = exportFilename(payload.exported_utc);
      a.click();
      URL.revokeObjectURL(a.href);
      refreshCliHandoff(a.download);
      ui.dirtySinceExport = false;
    });

    function refreshZoneUi() {
      renderAllZoneOverlays();
      updateInspectorBar();
      refreshStats();
      applyFilter();
    }

    function refreshReviewUi() {
      for (const card of document.querySelectorAll('.bar-card')) applyCardState(card);
      for (const sec of document.querySelectorAll('.system-block')) applySystemState(sec);
      for (const drawer of document.querySelectorAll('.code-drawer')) renderCodeDrawer(drawer);
      refreshZoneUi();
    }

    function refreshStaleBanner() {
      const banner = document.getElementById('stale-drafts-banner');
      if (!banner) return;
      const bars = Object.keys(state.stale_mei_edits.measures);
      const systems = Object.keys(state.stale_mei_edits.systems);
      banner.classList.toggle('is-hidden', !bars.length && !systems.length);
      const groups = [
        bars.length ? bars.length + ' bar(s) (' + bars.join(', ') + ')' : '',
        systems.length ? systems.length + ' system(s) (' + systems.join(', ') + ')' : '',
      ].filter(Boolean);
      banner.querySelector('[data-stale-drafts-text]').textContent = groups.length
        ? 'The MEI changed on disk for ' + groups.join(' and ') + '. Review the older XML drafts before using them.'
        : '';
    }

    function resolveStaleDrafts(keep) {
      for (const kind of Object.keys(MEI_EDIT_KEYS)) {
        const legacyIds = state.stale_legacy_mei_edit_targets[kind];
        if (keep) {
          for (const [id, draft] of Object.entries(state.stale_mei_edits[kind])) {
            state.legacy_mei_edit_targets[kind] = state.legacy_mei_edit_targets[kind].filter((target) => target !== id);
            if (legacyIds.includes(id)) state.legacy_mei_edit_targets[kind].push(id);
            setMeiEdit(kind, id, draft);
          }
        }
        state.stale_mei_edits[kind] = makeDict();
        state.stale_legacy_mei_edit_targets[kind] = [];
      }
      saveState();
      refreshStaleBanner();
      if (keep) refreshReviewUi();
    }
    document.getElementById('keep-stale-drafts-btn')?.addEventListener('click', () => resolveStaleDrafts(true));
    document.getElementById('discard-stale-drafts-btn')?.addEventListener('click', () => resolveStaleDrafts(false));

    function importCounts(snapshot) {
      const bars = Object.values(snapshot.grades);
      const systems = Object.values(snapshot.system_grades);
      const fields = {
        'Bar grades': bars.filter((rec) => rec.grade).length,
        'Bar notes': bars.filter((rec) => rec.note).length,
        'System grades': systems.filter((rec) => rec.grade).length,
        'System notes': systems.filter((rec) => rec.note).length,
        'Bar MEI XML edits': Object.keys(snapshot.measure_mei_edits).length,
        'System MEI XML edits': Object.keys(snapshot.system_mei_edits).length,
        'Zone edits': Object.keys(snapshot.zone_edits).length,
        'Facsimile link edits': Object.keys(snapshot.facs_links).length,
        'Stale XML drafts': Object.values(snapshot.stale_mei_edits || {}).reduce((n, drafts) => n + Object.keys(drafts).length, 0),
      };
      return fields;
    }

    const importInput = document.getElementById('import-input');
    let importAttempt = 0;
    document.getElementById('import-btn')?.addEventListener('click', () => importInput?.click());
    importInput?.addEventListener('change', async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const attempt = ++importAttempt;
      try {
        const content = await file.text();
        if (attempt !== importAttempt) return;
        const rawImport = JSON.parse(content);
        if (isPlainObject(rawImport.entries) && !rawImport.grades && !rawImport.system_grades) {
          const keys = Object.keys(rawImport.entries);
          const expectedPrefix = importContext.storage_prefix || PRODUCTION_STORAGE_PREFIX;
          if (keys.some((key) => !String(key).startsWith(expectedPrefix))) {
            throw new Error('Imported bundle storage keys are outside ' + expectedPrefix);
          }
        }
        const parsed = parseImportPayload(rawImport, {
          ...importContext,
          allowObsoleteGrades: isPlainObject(rawImport.meta),
        });
        const current = importCounts(state);
        const incoming = importCounts(parsed);
        if (Object.values(current).some(Boolean) && typeof confirm === 'function') {
          const counts = Object.entries(current).map(([label, count]) => label + ': ' + count + ' → ' + incoming[label]);
          if (!confirm('Replace this review with the imported JSON? Current → Imported\n\n' + counts.join('\n'))) return;
        }
        try {
          localStorage.setItem(STATE_KEY + ':pre-import', JSON.stringify({
            saved_utc: new Date().toISOString(), state: { ...state, meta: retainedMeta(), saved_utc: localSavedUtc },
          }));
        } catch {}

        const prevState = { ...state };
        const prevZoneUi = { undoStack: [...ui.undoStack], drawMode: ui.drawMode, selectedZoneId: ui.selectedZoneId };
        try {
          ui.cancelZoneDrag?.();
          // Rebase imported XML while retaining the validated zone and facs maps and original meta hash.
          const importedWithMeta = isPlainObject(rawImport.meta)
            ? { ...parsed, meta: rawImport.meta }
            : parsed;
          Object.assign(state, reconcileSavedState(importedWithMeta, baseline), {
            zone_edits: parsed.zone_edits,
            facs_links: parsed.facs_links,
            saved_meta: isPlainObject(rawImport.meta) ? { ...rawImport.meta } : (state.saved_meta || {}),
          });
          ui.undoStack.length = 0;
          ui.drawMode = false;
          if (ui.selectedZoneId && !getZoneById(ui.selectedZoneId)) ui.selectedZoneId = null;
          refreshReviewUi();
        } catch (err) {
          Object.assign(state, prevState);
          Object.assign(ui, prevZoneUi);
          refreshReviewUi();
          throw err;
        }
        if (prevZoneUi.selectedZoneId && !ui.selectedZoneId) clearPinnedSelection();
        saveState();
        refreshStaleBanner();
      } catch (err) {
        if (attempt === importAttempt && typeof alert === 'function') alert('Could not import JSON: ' + err.message);
      } finally {
        if (attempt === importAttempt) e.target.value = '';
      }
    });

    /* ---------- Offline Web Audio Playback Engine & Per-Note Highlighter ---------- */
    function speedToPercent(speed) {
      return Math.round(Math.round(speed * 10000) / 100);
    }

    function formatTempoSummary(speed, baseBpm) {
      const pct = speedToPercent(speed);
      const bpm = Math.max(1, Math.round(baseBpm * speed));
      return pct + '% · ♩' + bpm;
    }

    function isPlaybackTargetStale(kind, targetId) {
      if (kind === 'measure') {
        const sysNo = MEASURE_INFO[targetId]?.system;
        return hasOwn(state.measure_mei_edits, targetId) ||
          (sysNo !== undefined && hasOwn(state.system_mei_edits, String(sysNo)));
      }
      if (kind === 'system') {
        const sec = document.querySelector('.system-block[data-system="' + cssEscape(String(targetId)) + '"]');
        if (hasOwn(state.system_mei_edits, String(targetId))) return true;
        if (!sec) return false;
        return [...sec.querySelectorAll('.bar-card')].some((c) => hasOwn(state.measure_mei_edits, c.dataset.barId));
      }
      return false;
    }

    function updateAudioControlsUi() {
      const toggleBtn = document.getElementById('toggle-audio-btn');
      const audioRow = document.getElementById('audio-row');
      const stopBtn = document.getElementById('audio-stop-btn');
      const statusEl = document.getElementById('audio-status');
      const staleEl = document.getElementById('audio-stale-badge');
      const sliderEl = document.getElementById('audio-tempo-slider');
      const pctEl = document.getElementById('audio-tempo-pct');
      const bpmEl = document.getElementById('audio-tempo-bpm');
      const isPlaying = Boolean(audioRuntime.run);
      const pct = speedToPercent(audioPrefs.speed);
      const bpm = Math.max(1, Math.round(AUDIO_DATA.baseBpm * audioPrefs.speed));
      const minBpm = Math.max(1, Math.round(AUDIO_DATA.baseBpm * AUDIO_MIN_SPEED));
      const maxBpm = Math.max(minBpm + 1, Math.round(AUDIO_DATA.baseBpm * AUDIO_MAX_SPEED));
      const shown = AUDIO_DATA.hasAudio && (audioRuntime.barOpen || (isPlaying && !audioRuntime.barDismissedForRun));

      if (toggleBtn) {
        toggleBtn.textContent = (isPlaying ? '▶ ' : '♪ ') + formatTempoSummary(audioPrefs.speed, AUDIO_DATA.baseBpm);
        toggleBtn.classList.toggle('is-playing', isPlaying);
        toggleBtn.setAttribute('aria-expanded', shown ? 'true' : 'false');
      }
      if (audioRow) {
        audioRow.classList.toggle('is-hidden', !shown);
      }
      if (stopBtn) stopBtn.disabled = !isPlaying;

      if (sliderEl) sliderEl.value = String(pct);
      if (pctEl && document.activeElement !== pctEl) pctEl.value = String(pct);
      if (bpmEl) {
        bpmEl.min = String(minBpm);
        bpmEl.max = String(maxBpm);
        if (document.activeElement !== bpmEl) bpmEl.value = String(bpm);
      }

      for (const btn of document.querySelectorAll('#audio-speed-seg button[data-audio-speed]')) {
        btn.classList.toggle('active', Math.abs(Number(btn.dataset.audioSpeed) - audioPrefs.speed) < 0.0005);
      }
      for (const btn of document.querySelectorAll('#audio-timbre-seg button[data-audio-timbre]')) {
        btn.classList.toggle('active', btn.dataset.audioTimbre === audioPrefs.timbre);
      }
      const loopToggle = document.getElementById('audio-loop-toggle');
      if (loopToggle && loopToggle.checked !== audioPrefs.loop) {
        loopToggle.checked = audioPrefs.loop;
      }

      if (statusEl) {
        if (isPlaying) {
          const run = audioRuntime.run;
          if (run.kind === 'system') {
            const curM = audioRuntime.activeMeasureId && MEASURE_INFO[audioRuntime.activeMeasureId]?.measure_n;
            statusEl.textContent = 'Playing Sys ' + run.targetId + (curM ? ' · m. ' + curM : '');
          } else {
            const mn = MEASURE_INFO[run.targetId]?.measure_n || run.targetId;
            statusEl.textContent = 'Playing m. ' + mn + (audioPrefs.loop ? ' (Loop)' : '');
          }
        } else {
          statusEl.textContent = AUDIO_DATA.hasAudio ? 'Audio ready' : 'No audio data';
        }
      }
      if (staleEl) {
        const stale = isPlaying && isPlaybackTargetStale(audioRuntime.run.kind, audioRuntime.run.targetId);
        staleEl.classList.toggle('is-hidden', !stale);
      }
      if (!canObserveHeight) syncTopbarHeight();

      for (const btn of document.querySelectorAll('.play-btn[data-action="play-system"]')) {
        const active = isPlaying && audioRuntime.run.kind === 'system' && audioRuntime.run.targetId === btn.dataset.system;
        btn.classList.toggle('is-playing', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.textContent = active ? '■ Stop' : '▶ Play Sys';
      }
      for (const btn of document.querySelectorAll('.play-btn[data-action="play-measure"]')) {
        const active = isPlaying && audioRuntime.run.kind === 'measure' && audioRuntime.run.targetId === btn.dataset.measureId;
        btn.classList.toggle('is-playing', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.textContent = active ? '■' : '▶';
      }
    }

    function clearPlayingHighlights() {
      clearTrackedClasses(audioRuntime.activeNoteEls, ['vrv-playing']);
      clearTrackedClasses(audioRuntime.activeMeasureEls, ['vrv-measure-playing', 'zone-playing', 'is-playing-card']);
      for (const cls of ['vrv-playing', 'vrv-measure-playing', 'zone-playing', 'is-playing-card']) {
        for (const el of document.querySelectorAll('.' + cls)) {
          el.classList?.remove(cls);
        }
      }
      audioRuntime.activeNoteIds.clear();
      audioRuntime.activeMeasureId = null;
    }

    function applyPlayingHighlights(nextNoteIds, nextMeasureId, { force = false } = {}) {
      let notesChanged = force || nextNoteIds.size !== audioRuntime.activeNoteIds.size;
      if (!notesChanged) {
        for (const id of nextNoteIds) {
          if (!audioRuntime.activeNoteIds.has(id)) {
            notesChanged = true;
            break;
          }
        }
      }
      if (notesChanged) {
        clearTrackedClasses(audioRuntime.activeNoteEls, ['vrv-playing']);
        audioRuntime.activeNoteIds = new Set(nextNoteIds);
        for (const nid of nextNoteIds) {
          const esc = cssEscape(nid);
          for (const el of document.querySelectorAll('.verovio-svg [data-mei-id="' + esc + '"]')) {
            el.classList.add('vrv-playing');
            audioRuntime.activeNoteEls.push(el);
          }
        }
      }

      const measureChanged = nextMeasureId !== audioRuntime.activeMeasureId;
      if (force || measureChanged) {
        clearTrackedClasses(audioRuntime.activeMeasureEls, ['vrv-measure-playing', 'zone-playing', 'is-playing-card']);
        audioRuntime.activeMeasureId = nextMeasureId || null;
        if (nextMeasureId) {
          const mEsc = cssEscape(nextMeasureId);
          for (const el of document.querySelectorAll('.verovio-svg g.measure[data-mei-id="' + mEsc + '"]')) {
            el.classList.add('vrv-measure-playing');
            audioRuntime.activeMeasureEls.push(el);
          }
          const card = document.querySelector('.bar-card[data-bar-id="' + mEsc + '"]');
          if (card) {
            card.classList.add('is-playing-card');
            audioRuntime.activeMeasureEls.push(card);
          }
          const zid = getEffectiveFacsZoneForMeasure(nextMeasureId);
          if (zid) {
            const zEsc = cssEscape(zid);
            for (const el of document.querySelectorAll('.facs-zones-svg g.facs-zone[data-zone-id="' + zEsc + '"]')) {
              el.classList.add('zone-playing');
              audioRuntime.activeMeasureEls.push(el);
            }
          }
        }
        if (measureChanged) updateAudioControlsUi();
      }
    }

    function resyncPlayingHighlights() {
      if (!audioRuntime.run) return;
      applyPlayingHighlights(audioRuntime.activeNoteIds, audioRuntime.activeMeasureId, { force: true });
    }

    function ensureAudioContext() {
      const Ctor = globalThis.AudioContext || globalThis.webkitAudioContext;
      if (!Ctor) return null;
      if (!audioRuntime.ctx) {
        const ctx = new Ctor();
        const master = ctx.createGain();
        master.gain.value = 0.72;
        if (typeof ctx.createDynamicsCompressor === 'function') {
          const comp = ctx.createDynamicsCompressor();
          comp.threshold.value = -14;
          comp.knee.value = 18;
          comp.ratio.value = 4;
          comp.attack.value = 0.005;
          comp.release.value = 0.12;
          master.connect(comp);
          comp.connect(ctx.destination);
        } else {
          master.connect(ctx.destination);
        }
        if (typeof ctx.createPeriodicWave === 'function') {
          // Warm chamber organ harmonic spectrum (8' + 4' + gentle upper partials).
          const real = new Float32Array([0, 0, 0, 0, 0, 0, 0]);
          const imag = new Float32Array([0, 1.0, 0.52, 0.24, 0.12, 0.06, 0.03]);
          audioRuntime.organWave = ctx.createPeriodicWave(real, imag, { disableNormalization: false });
          // Mellow hammer-struck piano spectrum (strong fundamental, smooth upper rolloff).
          const pReal = new Float32Array([0, 0, 0, 0, 0, 0, 0]);
          const pImag = new Float32Array([0, 1.0, 0.42, 0.18, 0.08, 0.035, 0.015]);
          audioRuntime.pianoWave = ctx.createPeriodicWave(pReal, pImag, { disableNormalization: false });
        }
        audioRuntime.ctx = ctx;
        audioRuntime.masterGain = master;
      }
      return audioRuntime.ctx;
    }

    function staffPanValue(staffNum) {
      const staves = AUDIO_DATA.staves;
      if (staves.length <= 1) return 0;
      const idx = staves.findIndex((s) => s.n === staffNum);
      if (idx < 0) return 0;
      return -0.22 + (0.44 * idx) / (staves.length - 1);
    }

    function triggerSynthVoice(ctx, run, ev, whenSec, durSec) {
      const freq = midiPitchToHz(ev.pitch);
      const osc = ctx.createOscillator();
      const filter = typeof ctx.createBiquadFilter === 'function' ? ctx.createBiquadFilter() : null;
      const gain = ctx.createGain();
      const panner = typeof ctx.createStereoPanner === 'function' ? ctx.createStereoPanner() : null;

      const timbre = audioPrefs.timbre;
      const isHarpsichord = timbre === 'harpsichord';
      const isPiano = timbre === 'piano';
      if (isHarpsichord) {
        osc.type = 'sawtooth';
      } else if (isPiano && audioRuntime.pianoWave && typeof osc.setPeriodicWave === 'function') {
        osc.setPeriodicWave(audioRuntime.pianoWave);
      } else if (!isPiano && audioRuntime.organWave && typeof osc.setPeriodicWave === 'function') {
        osc.setPeriodicWave(audioRuntime.organWave);
      } else {
        osc.type = 'triangle';
      }
      osc.frequency.setValueAtTime(freq, whenSec);

      const safeDur = Math.max(0.015, durSec);
      const peak = isHarpsichord ? 0.18 : isPiano ? 0.20 : 0.14;
      const attack = Math.min(safeDur * 0.4, isPiano ? 0.004 : isHarpsichord ? 0.005 : 0.012);
      const release = isPiano ? 0.05 : isHarpsichord ? 0.03 : 0.035;
      const stopAt = whenSec + safeDur + release;

      gain.gain.setValueAtTime(0.0001, whenSec);
      gain.gain.linearRampToValueAtTime(peak, whenSec + attack);
      if (isHarpsichord) {
        const decayTarget = Math.max(0.012, peak * Math.exp(-safeDur / 0.55));
        gain.gain.exponentialRampToValueAtTime(decayTarget, whenSec + safeDur);
        gain.gain.linearRampToValueAtTime(0.0001, stopAt);
      } else if (isPiano) {
        const decayTarget = Math.max(0.008, peak * Math.exp(-safeDur / 1.15));
        gain.gain.exponentialRampToValueAtTime(decayTarget, whenSec + safeDur);
        gain.gain.linearRampToValueAtTime(0.0001, stopAt);
      } else {
        gain.gain.setValueAtTime(peak, Math.max(whenSec + attack, whenSec + safeDur - 0.01));
        gain.gain.linearRampToValueAtTime(0.0001, stopAt);
      }

      let chain = osc;
      if (filter) {
        filter.type = 'lowpass';
        if (isHarpsichord) {
          filter.frequency.setValueAtTime(Math.min(4800, freq * 7), whenSec);
          filter.frequency.exponentialRampToValueAtTime(Math.max(700, freq * 2), whenSec + Math.min(0.6, safeDur));
        } else if (isPiano) {
          filter.frequency.setValueAtTime(Math.min(4200, freq * 6), whenSec);
          filter.frequency.exponentialRampToValueAtTime(Math.max(650, freq * 1.8), whenSec + Math.min(0.9, safeDur));
        } else {
          filter.frequency.setValueAtTime(Math.max(1200, Math.min(3000, freq * 4.5)), whenSec);
        }
        chain.connect(filter);
        chain = filter;
      }
      chain.connect(gain);
      if (panner) {
        panner.pan.setValueAtTime(staffPanValue(ev.staff), whenSec);
        gain.connect(panner);
        panner.connect(audioRuntime.masterGain);
      } else {
        gain.connect(audioRuntime.masterGain);
      }

      const voice = { osc, gain, stopAt };
      run.voices.add(voice);
      osc.onended = () => {
        run.voices.delete(voice);
        try { osc.disconnect(); } catch {}
        try { filter?.disconnect(); } catch {}
        try { gain.disconnect(); } catch {}
        try { panner?.disconnect(); } catch {}
      };
      osc.start(whenSec);
      osc.stop(stopAt + 0.01);
    }

    function stopRunVoices(run) {
      if (!run || !audioRuntime.ctx) return;
      const now = audioRuntime.ctx.currentTime;
      for (const voice of run.voices) {
        try {
          voice.gain.gain.cancelScheduledValues(now);
          voice.gain.gain.setValueAtTime(Math.max(0.0001, voice.gain.gain.value || 0.0001), now);
          voice.gain.gain.linearRampToValueAtTime(0.0001, now + 0.025);
          voice.osc.stop(now + 0.03);
        } catch {}
      }
      run.voices.clear();
    }

    function clearReanchorTimer() {
      if (audioRuntime.reanchorTimer !== null) {
        clearTimeout(audioRuntime.reanchorTimer);
        audioRuntime.reanchorTimer = null;
      }
    }

    function stopPlayback() {
      ++audioRuntime.token;
      clearReanchorTimer();
      audioRuntime.barDismissedForRun = false;
      const run = audioRuntime.run;
      if (run) {
        if (run.schedTimer !== null) clearInterval(run.schedTimer);
        if (run.rafId !== null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(run.rafId);
        stopRunVoices(run);
        audioRuntime.run = null;
      }
      clearPlayingHighlights();
      updateAudioControlsUi();
    }

    function getSystemMeasureIds(sysNo) {
      const sec = document.querySelector('.system-block[data-system="' + cssEscape(String(sysNo)) + '"]');
      if (sec) {
        return [...sec.querySelectorAll('.bar-card')].map((c) => c.dataset.barId).filter(Boolean);
      }
      return Object.keys(MEASURE_INFO).filter((mid) => String(MEASURE_INFO[mid].system) === String(sysNo));
    }

    function currentRunScorePosMs() {
      const run = audioRuntime.run;
      if (!run || !audioRuntime.ctx) return 0;
      const elapsedSec = Math.max(0, audioRuntime.ctx.currentTime - run.ctxAnchorSec);
      return Math.min(run.plan.durationMs, run.scoreAnchorMs + elapsedSec * 1000 * run.speed);
    }

    async function playTarget(kind, targetId, { startOffsetMs = 0, toggleOffIfSame = true } = {}) {
      if (!AUDIO_DATA.hasAudio) return;
      const key = String(targetId);
      if (toggleOffIfSame && audioRuntime.run && audioRuntime.run.kind === kind && audioRuntime.run.targetId === key) {
        stopPlayback();
        return;
      }
      stopPlayback();

      if (kind === 'measure') {
        const card = document.querySelector('.bar-card[data-bar-id="' + cssEscape(key) + '"]');
        const host = card?.querySelector('.vrv-measure-host');
        if (host && host.dataset.vrvMounted !== '1') mountBarSvg(host);
      }

      const measureIds = kind === 'system' ? getSystemMeasureIds(key) : [key];
      const plan = buildPlaybackPlan(AUDIO_DATA, {
        kind,
        targetId: key,
        measureIds,
        mutedStaves: audioRuntime.mutedStaves,
      });
      if (!plan || plan.durationMs <= 0) return;

      const ctx = ensureAudioContext();
      if (!ctx) {
        const statusEl = document.getElementById('audio-status');
        if (statusEl) statusEl.textContent = 'Web Audio API unavailable in this browser';
        audioRuntime.barOpen = true;
        updateAudioControlsUi();
        return;
      }

      const token = ++audioRuntime.token;
      try {
        if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
          await ctx.resume();
        }
      } catch {
        if (token === audioRuntime.token) stopPlayback();
        return;
      }
      if (token !== audioRuntime.token) return;

      const clampedOffset = Math.max(0, Math.min(plan.durationMs, Number(startOffsetMs) || 0));
      const run = {
        token,
        kind,
        targetId: key,
        plan,
        speed: audioPrefs.speed,
        ctxAnchorSec: ctx.currentTime + 0.04,
        scoreAnchorMs: clampedOffset,
        nextAudioIdx: 0,
        voices: new Set(),
        schedTimer: null,
        rafId: null,
      };
      // Skip notes that already finished before clampedOffset.
      while (run.nextAudioIdx < plan.audioEvents.length && plan.audioEvents[run.nextAudioIdx].endMs <= clampedOffset) {
        run.nextAudioIdx++;
      }
      audioRuntime.barDismissedForRun = false;
      audioRuntime.run = run;
      updateAudioControlsUi();

      const LOOKAHEAD_SEC = 0.15;
      const advanceIfFinished = (now) => {
        const scorePosMs = now < run.ctxAnchorSec
          ? run.scoreAnchorMs
          : run.scoreAnchorMs + (now - run.ctxAnchorSec) * 1000 * run.speed;
        if (scorePosMs < plan.durationMs) return scorePosMs;
        if (audioPrefs.loop) {
          run.ctxAnchorSec = now + 0.05;
          run.scoreAnchorMs = 0;
          run.nextAudioIdx = 0;
          clearPlayingHighlights();
          return 0;
        }
        stopPlayback();
        return null;
      };

      const pumpScheduler = () => {
        if (audioRuntime.run !== run || token !== audioRuntime.token) return;
        const now = ctx.currentTime;
        if (advanceIfFinished(now) === null) return;
        const horizonScoreMs = run.scoreAnchorMs + (now + LOOKAHEAD_SEC - run.ctxAnchorSec) * 1000 * run.speed;
        while (run.nextAudioIdx < plan.audioEvents.length) {
          const ev = plan.audioEvents[run.nextAudioIdx];
          if (ev.startMs > horizonScoreMs) break;
          run.nextAudioIdx++;
          const effStartMs = Math.max(ev.startMs, run.scoreAnchorMs);
          if (ev.endMs <= effStartMs) continue;
          const startSec = run.ctxAnchorSec + (effStartMs - run.scoreAnchorMs) / (1000 * run.speed);
          const endSec = run.ctxAnchorSec + (ev.endMs - run.scoreAnchorMs) / (1000 * run.speed);
          const whenSec = Math.max(now + 0.005, startSec);
          const remDurSec = endSec - whenSec;
          if (remDurSec <= 0.015) continue;
          triggerSynthVoice(ctx, run, ev, whenSec, remDurSec);
        }
      };

      const stepFrame = () => {
        if (audioRuntime.run !== run || token !== audioRuntime.token) return;
        const now = ctx.currentTime;
        const scorePosMs = advanceIfFinished(now);
        if (scorePosMs === null) return;
        if (run.nextAudioIdx === 0 && scorePosMs === 0) pumpScheduler();
        const { noteIds, measureId } = activePlaybackAtTime(plan, scorePosMs);
        applyPlayingHighlights(noteIds, measureId);
        if (typeof requestAnimationFrame === 'function') {
          run.rafId = requestAnimationFrame(stepFrame);
        }
      };

      pumpScheduler();
      run.schedTimer = setInterval(pumpScheduler, 25);
      stepFrame();
    }

    function reanchorActivePlayback() {
      clearReanchorTimer();
      if (!audioRuntime.run) return;
      const { kind, targetId } = audioRuntime.run;
      const posMs = currentRunScorePosMs();
      playTarget(kind, targetId, { startOffsetMs: posMs, toggleOffIfSame: false });
    }

    function setAudioSpeed(nextSpeed, { reanchorMode = 'immediate' } = {}) {
      const sp = clampAudioSpeed(nextSpeed);
      audioPrefs.speed = sp;
      savePrefs();
      updateAudioControlsUi();
      clearReanchorTimer();
      if (!audioRuntime.run) return;
      if (reanchorMode === 'debounced') {
        audioRuntime.reanchorTimer = setTimeout(() => {
          audioRuntime.reanchorTimer = null;
          if (audioRuntime.run && audioRuntime.run.speed !== audioPrefs.speed) {
            reanchorActivePlayback();
          }
        }, 80);
      } else if (audioRuntime.run.speed !== audioPrefs.speed) {
        reanchorActivePlayback();
      }
    }

    function resolveKeyboardPlayTarget() {
      if (!AUDIO_DATA.hasAudio) return null;
      const item = ui.activeItemEl;
      if (item?.classList?.contains('bar-card')) {
        return { kind: 'measure', targetId: item.dataset.barId };
      }
      if (item?.classList?.contains('system-block')) {
        return { kind: 'system', targetId: item.dataset.system };
      }
      if (ui.pinnedMeasureId && hasOwn(AUDIO_DATA.measures, ui.pinnedMeasureId)) {
        return { kind: 'measure', targetId: ui.pinnedMeasureId };
      }
      return null;
    }

    function populateAudioStavesControls() {
      const wrap = document.getElementById('audio-staves-wrap');
      if (!wrap || typeof document.createElement !== 'function') return;
      if (!AUDIO_DATA.staves.length) {
        if (typeof wrap.replaceChildren === 'function') wrap.replaceChildren();
        return;
      }
      const nodes = [];
      const lbl = document.createElement('span');
      lbl.className = 'ctrl-label';
      lbl.textContent = 'Staves';
      nodes.push(lbl);
      for (const st of AUDIO_DATA.staves) {
        const l = document.createElement('label');
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = !audioRuntime.mutedStaves.has(st.n);
        cb.dataset.audioStaff = String(st.n);
        cb.addEventListener('change', () => {
          if (cb.checked) audioRuntime.mutedStaves.delete(st.n);
          else audioRuntime.mutedStaves.add(st.n);
          reanchorActivePlayback();
        });
        l.appendChild(cb);
        l.appendChild(document.createTextNode(' ' + st.label));
        nodes.push(l);
      }
      if (typeof wrap.replaceChildren === 'function') wrap.replaceChildren(...nodes);
    }

    populateAudioStavesControls();
    document.getElementById('toggle-audio-btn')?.addEventListener('click', () => {
      const isPlaying = Boolean(audioRuntime.run);
      const shown = AUDIO_DATA.hasAudio && (audioRuntime.barOpen || (isPlaying && !audioRuntime.barDismissedForRun));
      if (shown) {
        audioRuntime.barOpen = false;
        audioRuntime.barDismissedForRun = isPlaying;
      } else {
        audioRuntime.barOpen = true;
        audioRuntime.barDismissedForRun = false;
      }
      savePrefs();
      updateAudioControlsUi();
    });
    document.getElementById('audio-stop-btn')?.addEventListener('click', stopPlayback);
    const tempoSlider = document.getElementById('audio-tempo-slider');
    if (tempoSlider) {
      tempoSlider.addEventListener('input', () => {
        setAudioSpeed(Number(tempoSlider.value) / 100, { reanchorMode: 'debounced' });
      });
      tempoSlider.addEventListener('change', () => {
        setAudioSpeed(Number(tempoSlider.value) / 100, { reanchorMode: 'immediate' });
      });
    }
    const tempoPct = document.getElementById('audio-tempo-pct');
    if (tempoPct) {
      tempoPct.addEventListener('change', () => {
        const raw = tempoPct.value === '' ? NaN : Number(tempoPct.value);
        const pct = Number.isFinite(raw) ? Math.round(raw) : speedToPercent(audioPrefs.speed);
        setAudioSpeed(pct / 100, { reanchorMode: 'immediate' });
        tempoPct.value = String(speedToPercent(audioPrefs.speed));
      });
    }
    const tempoBpm = document.getElementById('audio-tempo-bpm');
    if (tempoBpm) {
      tempoBpm.addEventListener('change', () => {
        const raw = tempoBpm.value === '' ? NaN : Number(tempoBpm.value);
        const bpm = Number.isFinite(raw) ? Math.round(raw) : Math.round(AUDIO_DATA.baseBpm * audioPrefs.speed);
        setAudioSpeed(bpm / AUDIO_DATA.baseBpm, { reanchorMode: 'immediate' });
        tempoBpm.value = String(Math.max(1, Math.round(AUDIO_DATA.baseBpm * audioPrefs.speed)));
      });
    }
    for (const btn of document.querySelectorAll('#audio-speed-seg button[data-audio-speed]')) {
      btn.addEventListener('click', () => {
        const sp = Number(btn.dataset.audioSpeed);
        if (!Number.isFinite(sp)) return;
        setAudioSpeed(sp, { reanchorMode: 'immediate' });
      });
    }
    for (const btn of document.querySelectorAll('#audio-timbre-seg button[data-audio-timbre]')) {
      btn.addEventListener('click', () => {
        const tm = btn.dataset.audioTimbre;
        if (!VALID_AUDIO_TIMBRES.has(tm)) return;
        userSelectedTimbre = tm;
        audioPrefs.timbre = tm;
        savePrefs();
        updateAudioControlsUi();
        reanchorActivePlayback();
      });
    }
    document.getElementById('audio-loop-toggle')?.addEventListener('change', (e) => {
      audioPrefs.loop = Boolean(e.target.checked);
      savePrefs();
      updateAudioControlsUi();
    });
    for (const btn of document.querySelectorAll('.play-btn[data-action="play-system"]')) {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const sec = btn.closest('.system-block');
        if (sec && prefs.scope === 'system') activateItem(sec);
        playTarget('system', btn.dataset.system);
      });
    }
    for (const btn of document.querySelectorAll('.play-btn[data-action="play-measure"]')) {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const card = btn.closest('.bar-card');
        if (card && prefs.scope !== 'system') activateItem(card);
        playTarget('measure', btn.dataset.measureId);
      });
    }
    if (typeof globalThis.addEventListener === 'function') {
      globalThis.addEventListener('pagehide', () => {
        if (flushDwell(true)) saveState();
        flushDiskState(true);
        stopPlayback();
      });
    }

    const reviewerInput = document.getElementById('reviewer-name');
    if (reviewerInput) {
      reviewerInput.value = userPrefs.reviewer || '';
      reviewerInput.addEventListener('change', () => {
        userPrefs.reviewer = reviewerInput.value.trim();
        savePrefs();
      });
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) pauseDwell();
      else resumeDwell();
    });
    const win = (typeof window !== 'undefined' && window) ? window : globalThis;
    if (typeof win.addEventListener === 'function') {
      win.addEventListener('blur', () => {
        pauseDwell();
      });
      win.addEventListener('focus', () => {
        resumeDwell();
      });
    }

    applyPrefs();
    updateAudioControlsUi();
    refreshStaleBanner();
    refreshStats();
    applyFilter();
    syncTopbarHeight();
    void connectDiskSync();
  }

  globalThis.__REVIEW_WORKBENCH_INTERNALS__ = {
    VALID_PREFS,
    VALID_GRADES,
    VALID_ZONE_ACTIONS,
    AUDIO_MIN_SPEED,
    AUDIO_MAX_SPEED,
    VALID_AUDIO_SPEEDS,
    VALID_AUDIO_TIMBRES,
    VALID_POSITION_SORT,
    VALID_POSITION_RULER,
    EVENT_TAGS,
    escHtml,
    escAttr,
    sanitizePrefs,
    clampAudioSpeed,
    sanitizeAudioPrefs,
    sanitizePositionPrefs,
    midiPitchToHz,
    parseAudioData,
    buildPlaybackPlan,
    activePlaybackAtTime,
    normalizeBounds,
    clampZoneRect,
    applyZoneDrag,
    computeNeighborSnap,
    allocateCustomZoneId,
    reconcileSavedState,
    accumulateDwellSeconds,
    checkTargetStaleness,
    evaluateNoteBlocking,
    normalizeGradeRecord,
    MAX_DWELL_INTERVAL_S,
    hasReviewActivity,
    shouldHydrateFromServer,
    hashMeiText,
    formatZoneXml,
    buildZoneDiffs,
    parseImportPayload,
    highlightMeiXml,
    validateMeiFragment,
    buildUnifiedDiff,
    initWorkbench,
  };

  initWorkbench();
})();
