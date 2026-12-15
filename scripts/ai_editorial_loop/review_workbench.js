/* Interactive MEI Review Workbench (v2) client script.
 * Inlined into offline-ready HTML review dashboards by review_3pane.py.
 */
(function () {
  'use strict';

  const VALID_PREFS = {
    layout: new Set(['stacked', 'side']),
    scope: new Set(['both', 'system', 'measures']),
    raw: new Set(['hidden', 'shown']),
    code: new Set(['hidden', 'dsl', 'mei', 'both']),
    zoom: new Set(['s', 'm', 'l']),
  };

  const VALID_GRADES = new Set(['', 'pass', 'minor', 'major']);

  const EVENT_TAGS = new Set([
    'syl', 'verse', 'dir', 'fing', 'tie', 'slur', 'fermata',
    'repeatMark', 'annot', 'accid', 'clef', 'dynam', 'tempo',
    'ornam', 'trill', 'mordent', 'turn', 'pedal',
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

  function looksLikeGradeRecord(val) {
    if (!isPlainObject(val)) return false;
    if (hasOwn(val, 'grade') && typeof val.grade === 'string' && VALID_GRADES.has(val.grade)) {
      return !hasOwn(val, 'note') || typeof val.note === 'string';
    }
    return false;
  }

  function makeDict(src) {
    const out = Object.create(null);
    if (src) {
      for (const [k, v] of Object.entries(src)) out[k] = v;
    }
    return out;
  }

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

  function parseImportPayload(data, expectedContext) {
    if (!isPlainObject(data)) {
      throw new Error('Review JSON must be an object');
    }
    const expectedStem = expectedContext?.bsb_stem || '';
    const validBarIds = expectedContext?.validBarIds || null;
    const validSysIds = expectedContext?.validSysIds || null;

    const containerKeys = ['grades', 'system_grades', 'measure_mei_edits', 'system_mei_edits'];
    const hasContainerKey = containerKeys.some((k) => hasOwn(data, k));
    const entries = Object.entries(data);
    const allBareRecords = entries.length > 0 && entries.every(([, v]) => looksLikeGradeRecord(v));

    if (!hasContainerKey || allBareRecords) {
      return {
        grades: validateGradeMap(data, 'grades', validBarIds),
        system_grades: Object.create(null),
        measure_mei_edits: Object.create(null),
        system_mei_edits: Object.create(null),
      };
    }
    if (expectedStem && isPlainObject(data.meta) && typeof data.meta.bsb_stem === 'string' && data.meta.bsb_stem && data.meta.bsb_stem !== expectedStem) {
      throw new Error('Review JSON belongs to ' + data.meta.bsb_stem + ', not ' + expectedStem);
    }
    return {
      grades: validateGradeMap(data.grades, 'grades', validBarIds),
      system_grades: validateGradeMap(data.system_grades, 'system_grades', validSysIds),
      measure_mei_edits: validateXmlEditMap(data.measure_mei_edits, 'measure_mei_edits', validBarIds),
      system_mei_edits: validateXmlEditMap(data.system_mei_edits, 'system_mei_edits', validSysIds),
    };
  }

  /* ---------- High-Signal, Low-DOM MEI XML Syntax Highlighter & ID Cross-Linker ---------- */
  function highlightAttrs(attrsRaw) {
    const attrRe = /([A-Za-z_][\w:.-]*)(\s*=\s*)(?:"([^"]*)"|'([^']*)')/g;
    let res = '';
    let last = 0;
    let am;
    while ((am = attrRe.exec(attrsRaw)) !== null) {
      res += escHtml(attrsRaw.slice(last, am.index));
      last = attrRe.lastIndex;
      const [, aName, eq, dVal, sVal] = am;
      const quote = dVal !== undefined ? '"' : "'";
      const rawVal = dVal !== undefined ? dVal : sVal;
      const safeVal = escHtml(rawVal);
      if (aName === 'xml:id' && rawVal) {
        res +=
          '<span class="x-attr-align">xml:id</span>' +
          escHtml(eq) +
          quote +
          '<span class="mei-id-ref" data-ref="' + escAttr(rawVal) + '">' + safeVal + '</span>' +
          quote;
      } else if (aName === 'startid' || aName === 'endid' || aName === 'plist') {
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
    return res;
  }

  function highlightMeiXml(xml) {
    if (!xml) return '<span class="muted">(No MEI XML)</span>';
    // Highlight high-signal event/text tags, text nodes, and interactive xml:id/#ref links.
    // Handles quoted `>` inside attribute values, unclosed comments, and bare `<` losslessly.
    const tokenRe = /(<!--[\s\S]*?(?:-->|$)|<\/?[A-Za-z_][\w:.-]*(?:\s+(?:"[^"]*"|'[^']*'|[^<>"'])*)?\/?>|[^<]+|<)/g;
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
        const attrsHtml = highlightAttrs(attrsRaw);
        if (isEv) {
          out +=
            '<span class="x-tag-ev">&lt;' + slash + escHtml(name) + '</span>' +
            attrsHtml +
            '<span class="x-tag-ev">' + selfClose + '&gt;</span>';
        } else {
          out += '&lt;' + slash + escHtml(name) + attrsHtml + selfClose + '&gt;';
        }
      } else if (tok.trim()) {
        out += '<span class="x-txt">' + escHtml(tok) + '</span>';
      } else {
        out += escHtml(tok);
      }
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
    // Single oversized hunk: truncate body lines cleanly with notice
    const flat = kept[0];
    return (
      flat.slice(0, maxLines).join('\n') +
      '\n# ... (' + (flat.length - maxLines) + ' more lines; use JSON export for full XML)'
    );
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

    const validBarIds = new Set([...document.querySelectorAll('.bar-card')].map((c) => c.dataset.barId));
    const validSysIds = new Set([...document.querySelectorAll('.system-block')].map((s) => s.dataset.system));
    const importContext = { bsb_stem: META.bsb_stem, validBarIds, validSysIds };

    const STATE_KEY = 'ddt-01-review-v2:' + META.bsb_stem + ':' + META.review_id;
    const LEGACY_STATE_KEY = 'ddt-01-3pane-review:' + META.bsb_stem + ':' + META.review_id;
    const PREFS_KEY = 'ddt-01-review-v2-prefs';

    const state = {
      grades: Object.create(null),
      system_grades: Object.create(null),
      measure_mei_edits: Object.create(null),
      system_mei_edits: Object.create(null),
    };
    try {
      const rawSaved = localStorage.getItem(STATE_KEY);
      if (rawSaved) {
        Object.assign(state, parseImportPayload(JSON.parse(rawSaved)));
      } else {
        const legacySaved = localStorage.getItem(LEGACY_STATE_KEY);
        if (legacySaved) {
          state.grades = parseImportPayload(JSON.parse(legacySaved)).grades;
        }
      }
    } catch {}

    const userPrefs = {};
    try {
      const savedPrefs = JSON.parse(localStorage.getItem(PREFS_KEY) || 'null');
      if (isPlainObject(savedPrefs)) {
        for (const key of Object.keys(VALID_PREFS)) {
          if (VALID_PREFS[key].has(savedPrefs[key])) {
            userPrefs[key] = savedPrefs[key];
          }
        }
      }
    } catch {}
    let prefs = sanitizePrefs(userPrefs, META.defaults);
    let appliedScope = null;

    function saveState() {
      try { localStorage.setItem(STATE_KEY, JSON.stringify(state)); } catch {}
    }
    function savePrefs() {
      try { localStorage.setItem(PREFS_KEY, JSON.stringify(userPrefs)); } catch {}
    }

    function applyPrefs(persist = false) {
      prefs = sanitizePrefs(prefs, META.defaults);
      document.body.dataset.layout = prefs.layout;
      document.body.dataset.scope = prefs.scope;
      document.body.dataset.raw = prefs.raw;
      document.body.dataset.code = prefs.code;
      document.body.dataset.zoom = prefs.zoom;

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
      if (persist) savePrefs();
    }

    for (const seg of document.querySelectorAll('.seg[data-setting]')) {
      const key = seg.dataset.setting;
      for (const btn of seg.querySelectorAll('button[data-val]')) {
        btn.addEventListener('click', () => {
          prefs[key] = btn.dataset.val;
          userPrefs[key] = btn.dataset.val;
          applyPrefs(true);
          applyFilter();
        });
      }
    }

    const rawToggleBtn = document.getElementById('toggle-raw-btn');
    if (rawToggleBtn) {
      rawToggleBtn.addEventListener('click', () => {
        prefs.raw = prefs.raw === 'shown' ? 'hidden' : 'shown';
        userPrefs.raw = prefs.raw;
        applyPrefs(true);
      });
    }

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

    function computeStats() {
      const cards = [...document.querySelectorAll('.bar-card')];
      let pass = 0;
      let minor = 0;
      let major = 0;
      for (const card of cards) {
        const g = state.grades[card.dataset.barId]?.grade || '';
        if (g === 'pass') pass++;
        else if (g === 'minor') minor++;
        else if (g === 'major') major++;
      }
      const graded = pass + minor + major;
      const exact = graded ? ((100 * pass) / graded).toFixed(1) + '%' : '–';
      const ok = graded ? ((100 * (pass + minor)) / graded).toFixed(1) + '%' : '–';

      const sysBlocks = [...document.querySelectorAll('.system-block')];
      let sysGraded = 0;
      let sysPass = 0;
      let sysMinor = 0;
      let sysMajor = 0;
      for (const sec of sysBlocks) {
        const g = state.system_grades[sec.dataset.system]?.grade || '';
        if (g) sysGraded++;
        if (g === 'pass') sysPass++;
        else if (g === 'minor') sysMinor++;
        else if (g === 'major') sysMajor++;
      }
      const meiEdits = Object.keys(state.measure_mei_edits).length + Object.keys(state.system_mei_edits).length;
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
        overlapping_mei_edits: findOverlappingMeiEdits().length,
      };
    }

    function buildPayload() {
      return {
        meta: META,
        view_settings: prefs,
        summary: computeStats(),
        exported_utc: new Date().toISOString(),
        overlapping_mei_edits: findOverlappingMeiEdits(),
        system_grades: state.system_grades,
        grades: state.grades,
        system_mei_edits: state.system_mei_edits,
        measure_mei_edits: state.measure_mei_edits,
      };
    }

    function buildTextSummary() {
      const s = computeStats();
      const overlaps = findOverlappingMeiEdits();
      const overlapBySys = new Map(overlaps.map((o) => [String(o.system), o]));
      const lines = [
        '# MEI Review: ' + META.bsb_stem + ' (DdT p. ' + META.printed_page + ') [' + META.review_id + ']',
        'Systems: ' + s.sys_graded + '/' + s.total_systems + ' graded (Pass:' + s.sys_pass + ' Minor:' + s.sys_minor + ' Major:' + s.sys_major + ') | ' +
        'Bars: ' + s.graded + '/' + s.total + ' graded (Pass:' + s.pass + ' Minor:' + s.minor + ' Major:' + s.major + ' | Exact:' + s.exact + ') | MEI XML Edits: ' + s.mei_edits,
      ];
      if (overlaps.length) {
        const desc = overlaps
          .map((o) => 'System ' + o.system + ' (' + o.bars.map((b) => 'm.' + b.measure_n).join(', ') + ')')
          .join('; ');
        lines.push('WARNING: Overlapping system + measure MEI edits (reconcile before applying): ' + desc);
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
      } else if (!sysItems.length) {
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
      if (!hasEdited) {
        statusEl.textContent = '';
        statusEl.className = 'xml-status';
        return;
      }
      const cur = store[id];
      const v = validateMeiFragment(cur);
      let overlapNote = '';
      if (kind === 'system') {
        const sec = drawer.closest('.system-block');
        const editedBars = sec
          ? [...sec.querySelectorAll('.bar-card')]
              .filter((c) => hasOwn(state.measure_mei_edits, c.dataset.barId))
              .map((c) => 'm.' + c.dataset.measureN)
          : [];
        if (editedBars.length) {
          overlapNote = ' · ⚠ overlaps bar edit(s): ' + editedBars.join(', ');
        }
      } else {
        const card = drawer.closest('.bar-card');
        if (card && hasOwn(state.system_mei_edits, card.dataset.system)) {
          overlapNote = ' · ⚠ overlaps System ' + card.dataset.system + ' edit';
        }
      }
      if (!v.ok) {
        statusEl.textContent = 'XML error: ' + v.error + overlapNote;
        statusEl.className = 'xml-status err';
      } else {
        statusEl.textContent = 'Modified · XML valid ✓' + overlapNote;
        statusEl.className = 'xml-status ' + (overlapNote ? 'err' : 'ok');
      }
    }

    function refreshStats() {
      const s = computeStats();
      const setText = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
      };
      setText('stat-sys', 'Sys: ' + s.sys_graded + '/' + s.total_systems);
      setText('stat-graded', 'Bars: ' + s.graded + '/' + s.total);
      setText('stat-pass', 'Pass: ' + s.pass);
      setText('stat-minor', 'Minor: ' + s.minor);
      setText('stat-major', 'Major: ' + s.major);
      setText('stat-acc', 'Exact: ' + s.exact + ' · Ok: ' + s.ok);
      const edPill = document.getElementById('stat-edits');
      if (edPill) {
        edPill.textContent = 'MEI Edits: ' + s.mei_edits + (s.overlapping_mei_edits ? ' (⚠ overlap)' : '');
        edPill.classList.toggle('is-hidden', s.mei_edits === 0);
      }
      for (const drawer of document.querySelectorAll('.code-drawer')) {
        updateDrawerStatus(drawer);
      }
      refreshExportBox();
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

    /* ---------- Code Drawer Wiring (Syntax Highlight + ID Linker + Live MEI Editor) ---------- */
    function getCurrentMei(kind, id) {
      if (kind === 'system') {
        return hasOwn(state.system_mei_edits, id) ? state.system_mei_edits[id] : (ORIG_MEI.systems[id] || '');
      }
      return hasOwn(state.measure_mei_edits, id) ? state.measure_mei_edits[id] : (ORIG_MEI.measures[id] || '');
    }
    function getOrigMei(kind, id) {
      return kind === 'system' ? (ORIG_MEI.systems[id] || '') : (ORIG_MEI.measures[id] || '');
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

    function highlightRefInDrawer(drawer, refId) {
      if (!refId) return;
      if (drawer.dataset.meiRendered !== '1') renderCodeDrawer(drawer, true);
      for (const el of drawer.querySelectorAll('.mei-id-ref.id-hl')) el.classList.remove('id-hl');
      const matches = [...drawer.querySelectorAll('.mei-id-ref')].filter((el) => el.dataset.ref === refId);
      for (const el of matches) el.classList.add('id-hl');
      if (matches.length && typeof matches[0].scrollIntoView === 'function') {
        matches[0].scrollIntoView({ block: 'nearest', inline: 'nearest' });
      }
    }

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

      drawer.addEventListener('click', (e) => {
        const refEl = e.target.closest('[data-ref]');
        if (!refEl) return;
        const ref = refEl.dataset.ref;
        if (ref) highlightRefInDrawer(drawer, ref);
      });

      editBtn.addEventListener('click', () => {
        const entering = editor.classList.contains('is-hidden');
        editor.classList.toggle('is-hidden', !entering);
        view.classList.toggle('is-hidden', entering);
        editBtn.classList.toggle('active', entering);
        editBtn.textContent = entering ? 'Done Editing' : (kind === 'system' ? 'Edit System MEI' : 'Edit MEI');
        if (entering) {
          editor.value = getCurrentMei(kind, id);
          editor.focus();
        } else {
          renderCodeDrawer(drawer, true);
          applyFilter();
        }
      });

      editor.addEventListener('input', () => {
        const val = editor.value;
        const orig = getOrigMei(kind, id);
        const store = kind === 'system' ? state.system_mei_edits : state.measure_mei_edits;
        if (val === orig) delete store[id];
        else store[id] = val;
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
        const store = kind === 'system' ? state.system_mei_edits : state.measure_mei_edits;
        delete store[id];
        renderCodeDrawer(drawer);
        saveState();
        refreshStats();
        applyFilter();
      });

      expandBtn.addEventListener('click', () => {
        const exp = view.classList.toggle('expanded');
        expandBtn.textContent = exp ? 'Collapse' : 'Expand';
      });

      copyBtn.addEventListener('click', () => {
        copyTextToClipboard(getCurrentMei(kind, id), statusEl, 'XML copied!');
      });
    }

    /* ---------- Measure Card & System Block Grading Wiring ---------- */
    function applyCardState(card) {
      const rec = state.grades[card.dataset.barId] || { grade: '', note: '' };
      card.dataset.grade = rec.grade || '';
      for (const btn of card.querySelectorAll('.grade-btn[data-grade]')) {
        btn.classList.toggle('active', btn.dataset.grade !== '' && btn.dataset.grade === rec.grade);
      }
      const ta = card.querySelector('.bar-note');
      const note = String(rec.note ?? '');
      if (ta && ta.value !== note) ta.value = note;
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
    }

    for (const card of document.querySelectorAll('.bar-card')) {
      applyCardState(card);
      for (const btn of card.querySelectorAll('.grade-btn[data-grade]')) {
        btn.addEventListener('click', () => {
          const id = card.dataset.barId;
          const g = btn.dataset.grade;
          const note = card.querySelector('.bar-note').value;
          if (!g && !note) delete state.grades[id];
          else state.grades[id] = { measure_n: card.dataset.measureN, system: Number(card.dataset.system), grade: g, note };
          applyCardState(card);
          saveState();
          refreshStats();
          applyFilter();
        });
      }
      const barNote = card.querySelector('.bar-note');
      barNote.addEventListener('input', (e) => {
        const id = card.dataset.barId;
        const prev = state.grades[id] || { measure_n: card.dataset.measureN, system: Number(card.dataset.system), grade: '' };
        if (!prev.grade && !e.target.value) delete state.grades[id];
        else state.grades[id] = { ...prev, note: e.target.value };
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
          const g = btn.dataset.sysGrade;
          const note = sec.querySelector('.sys-note').value;
          if (!g && !note) delete state.system_grades[sn];
          else state.system_grades[sn] = { system: Number(sn), bar_range: sec.dataset.barRange, grade: g, note };
          applySystemState(sec);
          saveState();
          refreshStats();
          applyFilter();
        });
      }

      const sysNote = sec.querySelector('.sys-note');
      sysNote.addEventListener('input', (e) => {
        const prev = state.system_grades[sn] || { system: Number(sn), bar_range: sec.dataset.barRange, grade: '' };
        if (!prev.grade && !e.target.value) delete state.system_grades[sn];
        else state.system_grades[sn] = { ...prev, note: e.target.value };
        saveState();
        refreshExportBox();
      });
      sysNote.addEventListener('change', applyFilter);
      sysNote.addEventListener('blur', applyFilter);

      sec.querySelector('[data-action="pass-all-bars"]').addEventListener('click', () => {
        for (const card of sec.querySelectorAll('.bar-card')) {
          const id = card.dataset.barId;
          const prev = state.grades[id] || { measure_n: card.dataset.measureN, system: Number(sn), note: '' };
          state.grades[id] = { ...prev, grade: 'pass' };
          applyCardState(card);
        }
        const prevSys = state.system_grades[sn] || { system: Number(sn), bar_range: sec.dataset.barRange, note: '' };
        if (!prevSys.grade) {
          state.system_grades[sn] = { ...prevSys, grade: 'pass' };
          applySystemState(sec);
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
      });
    }

    /* ---------- Filtering (Measure & System-Wide Aware) ---------- */
    function applyFilter() {
      const mode = document.getElementById('filter-select')?.value || 'all';
      for (const card of document.querySelectorAll('.bar-card')) {
        const id = card.dataset.barId;
        const rec = state.grades[id] || { grade: '', note: '' };
        const g = rec.grade || '';
        const hasEditOrNote = Boolean(String(rec.note ?? '').trim() || hasOwn(state.measure_mei_edits, id));
        let show = true;
        if (mode === 'ungraded') show = !g;
        else if (mode === 'issues') show = g === 'minor' || g === 'major';
        else if (mode === 'flagged') show = card.dataset.flagged === '1';
        else if (mode === 'kb') show = card.dataset.kb === '1';
        else if (mode === 'events') show = card.dataset.events === '1';
        else if (mode === 'modified') show = hasEditOrNote;
        card.classList.toggle('is-hidden', !show);
      }
      for (const sec of document.querySelectorAll('.system-block')) {
        if (prefs.scope !== 'system' || mode === 'all') {
          sec.classList.remove('is-hidden');
          continue;
        }
        const sn = sec.dataset.system;
        const rec = state.system_grades[sn] || { grade: '', note: '' };
        const g = rec.grade || '';
        const hasSysEditOrNote = Boolean(String(rec.note ?? '').trim() || hasOwn(state.system_mei_edits, sn));
        const cards = [...sec.querySelectorAll('.bar-card')];
        const hasChildIssue = cards.some((c) => {
          const cg = state.grades[c.dataset.barId]?.grade || '';
          return cg === 'minor' || cg === 'major';
        });
        const hasChildEditOrNote = cards.some((c) => {
          const cid = c.dataset.barId;
          const crec = state.grades[cid] || { note: '' };
          return Boolean(String(crec.note ?? '').trim() || hasOwn(state.measure_mei_edits, cid));
        });
        let show = true;
        if (mode === 'ungraded') show = !g;
        else if (mode === 'issues') show = g === 'minor' || g === 'major' || hasChildIssue;
        else if (mode === 'flagged') show = sec.dataset.flagged === '1';
        else if (mode === 'kb') show = sec.dataset.kb === '1';
        else if (mode === 'events') show = sec.dataset.events === '1';
        else if (mode === 'modified') show = hasSysEditOrNote || hasChildEditOrNote;
        sec.classList.toggle('is-hidden', !show);
      }
    }

    /* ---------- Keyboard Shortcuts (ignored while typing) ---------- */
    document.addEventListener('keydown', (e) => {
      const tag = (e.target && e.target.tagName) || '';
      if (tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || e.ctrlKey || e.metaKey || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === 'l') {
        prefs.layout = prefs.layout === 'stacked' ? 'side' : 'stacked';
        userPrefs.layout = prefs.layout;
        applyPrefs(true);
      } else if (k === 'r') {
        prefs.raw = prefs.raw === 'shown' ? 'hidden' : 'shown';
        userPrefs.raw = prefs.raw;
        applyPrefs(true);
      } else if (k === 's') {
        const order = ['both', 'system', 'measures'];
        prefs.scope = order[(order.indexOf(prefs.scope) + 1) % order.length];
        userPrefs.scope = prefs.scope;
        applyPrefs(true);
        applyFilter();
      } else if (k === 'c') {
        const order = ['mei', 'both', 'dsl', 'hidden'];
        prefs.code = order[(order.indexOf(prefs.code) + 1) % order.length];
        userPrefs.code = prefs.code;
        applyPrefs(true);
      }
    });

    document.getElementById('filter-select')?.addEventListener('change', applyFilter);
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

    document.getElementById('export-btn')?.addEventListener('click', () => {
      const payload = buildPayload();
      const blob = new Blob([JSON.stringify(payload, null, 2) + '\n'], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = META.bsb_stem + '_review_v2.json';
      a.click();
      URL.revokeObjectURL(a.href);
    });

    document.getElementById('import-input')?.addEventListener('change', async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      let parsed;
      try {
        parsed = parseImportPayload(JSON.parse(await file.text()), importContext);
      } catch (err) {
        if (typeof alert === 'function') alert('Could not import JSON: ' + err.message);
        e.target.value = '';
        return;
      }
      const prevState = {
        grades: makeDict(state.grades),
        system_grades: makeDict(state.system_grades),
        measure_mei_edits: makeDict(state.measure_mei_edits),
        system_mei_edits: makeDict(state.system_mei_edits),
      };
      try {
        state.grades = parsed.grades;
        state.system_grades = parsed.system_grades;
        state.measure_mei_edits = parsed.measure_mei_edits;
        state.system_mei_edits = parsed.system_mei_edits;
        for (const card of document.querySelectorAll('.bar-card')) applyCardState(card);
        for (const sec of document.querySelectorAll('.system-block')) applySystemState(sec);
        for (const drawer of document.querySelectorAll('.code-drawer')) renderCodeDrawer(drawer);
        refreshStats();
        applyFilter();
        saveState();
      } catch (err) {
        Object.assign(state, prevState);
        for (const card of document.querySelectorAll('.bar-card')) applyCardState(card);
        for (const sec of document.querySelectorAll('.system-block')) applySystemState(sec);
        for (const drawer of document.querySelectorAll('.code-drawer')) renderCodeDrawer(drawer);
        refreshStats();
        applyFilter();
        if (typeof alert === 'function') alert('Could not import JSON: ' + err.message);
      } finally {
        e.target.value = '';
      }
    });

    applyPrefs();
    refreshStats();
    applyFilter();
  }

  globalThis.__REVIEW_WORKBENCH_INTERNALS__ = {
    VALID_PREFS,
    VALID_GRADES,
    EVENT_TAGS,
    escHtml,
    escAttr,
    sanitizePrefs,
    parseImportPayload,
    highlightMeiXml,
    validateMeiFragment,
    buildUnifiedDiff,
    initWorkbench,
  };

  initWorkbench();
})();
