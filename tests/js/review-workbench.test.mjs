import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WORKBENCH_JS_PATH = path.resolve(__dirname, '../../scripts/ai_editorial_loop/review_workbench.js');
const WORKBENCH_SRC = fs.readFileSync(WORKBENCH_JS_PATH, 'utf8');

function loadInternals(extraGlobals = {}) {
  const ctx = {
    console,
    setTimeout,
    clearTimeout,
    URL,
    Blob,
    ...extraGlobals,
  };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInNewContext(WORKBENCH_SRC, ctx, { filename: 'review_workbench.js' });
  return { internals: ctx.__REVIEW_WORKBENCH_INTERNALS__, ctx };
}

test('review_workbench.js parses cleanly and exposes pure helpers without DOM', () => {
  const { internals } = loadInternals();
  assert.equal(typeof internals.highlightMeiXml, 'function');
  assert.equal(typeof internals.buildUnifiedDiff, 'function');
  assert.equal(typeof internals.validateMeiFragment, 'function');
  assert.equal(typeof internals.sanitizePrefs, 'function');
  assert.equal(typeof internals.parseImportPayload, 'function');
  assert.equal(WORKBENCH_SRC.toLowerCase().includes('</script'), false);
});

test('highlightMeiXml handles event tags, attr whitespace, quoted lookalikes, unclosed comments, and bare <', () => {
  const { internals } = loadInternals();
  const { highlightMeiXml } = internals;

  assert.match(highlightMeiXml(''), /No MEI XML/);

  const xml = [
    '<!-- <note xml:id="ignored"/> -->',
    '<measure xml:id="m1" n="1">',
    '  <note xml:id="n1" pname="c" oct="4" data-startid="#nope" label=\'startid="#fake"\'>',
    '    <verse><syl wordpos="i">Chri</syl></verse>',
    '  </note>',
    '  <tie xml:id="t1" startid = \'#n1\' endid="#n2" plist="#n1 #n2"/>',
    '</measure>',
  ].join('\n');
  const html = highlightMeiXml(xml);

  // Comment keeps xml:id unlinked inside .x-cmt
  assert.match(html, /<span class="x-cmt">&lt;!-- &lt;note xml:id="ignored"\/&gt; --&gt;<\/span>/);
  // Event tags highlighted, structural tags plain
  assert.match(html, /<span class="x-tag-ev">&lt;syl<\/span>/);
  assert.match(html, /<span class="x-tag-ev">&lt;tie<\/span>/);
  assert.doesNotMatch(html, /<span class="x-tag-ev">&lt;measure/);
  assert.doesNotMatch(html, /<span class="x-tag-ev">&lt;note/);
  // Text node highlighted
  assert.match(html, /<span class="x-txt">Chri<\/span>/);
  // xml:id, startid with whitespace around `=`, endid, multi-ref plist linked
  assert.match(html, /data-ref="n1">n1<\/span>/);
  assert.match(html, /<span class="x-attr-align">startid<\/span> = '<span class="mei-id-ref" data-ref="n1">#n1<\/span>'/);
  assert.match(html, /data-ref="n2">#n2<\/span>/);
  // Hyphenated attr and lookalike text inside another attribute's value NOT falsely linked
  assert.match(html, /data-startid="#nope"/);
  assert.doesNotMatch(html, /data-ref="nope"/);
  assert.doesNotMatch(html, /data-ref="fake"/);

  // Unfinished comment must keep inner markup unlinked inside .x-cmt
  const unclosed = '<!-- <tie startid="#n1"/> still typing';
  const unclosedHtml = highlightMeiXml(unclosed);
  assert.match(unclosedHtml, /^<span class="x-cmt">.*<\/span>$/);
  assert.doesNotMatch(unclosedHtml, /data-ref=/);

  // Quoted `>` inside an attribute value must not break tag tokenization or link lookalikes
  const quotedGt = '<note label=\'startid="#fake" > ok\' xml:id="n1"/>';
  const quotedGtHtml = highlightMeiXml(quotedGt);
  assert.doesNotMatch(quotedGtHtml, /data-ref="fake"/);
  assert.match(quotedGtHtml, /data-ref="n1">n1<\/span>/);

  // Malformed XML with bare `<` must never drop characters
  const broken = '<note pname="c" <broken a < b';
  const brokenHtml = highlightMeiXml(broken);
  const plainText = brokenHtml
    .replace(/<[^>]+>/g, '')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
  assert.equal(plainText, broken);
});

test('buildUnifiedDiff produces standard unified diffs (1-char prefix, empty ranges, multi-hunk, fallback)', () => {
  const { internals } = loadInternals();
  const { buildUnifiedDiff } = internals;

  assert.equal(buildUnifiedDiff('a\nb', 'a\nb'), '');

  // Pure insertion into empty text uses standard @@ -0,0 +1,1 @@, 1-char `+`, and no-newline marker
  assert.equal(
    buildUnifiedDiff('', '<measure n="1"/>\n'),
    '@@ -0,0 +1,1 @@\n+<measure n="1"/>'
  );
  assert.equal(
    buildUnifiedDiff('', '<measure n="1"/>'),
    '@@ -0,0 +1,1 @@\n+<measure n="1"/>\n\\ No newline at end of file'
  );

  // Pure deletion to empty text uses standard @@ -1,1 +0,0 @@ and 1-char `-` prefix
  assert.equal(
    buildUnifiedDiff('<measure n="1"/>\n', ''),
    '@@ -1,1 +0,0 @@\n-<measure n="1"/>'
  );

  // Trailing-newline-only edit emits `\ No newline at end of file`, NOT an added blank line
  assert.equal(
    buildUnifiedDiff('<measure/>', '<measure/>\n'),
    '@@ -1,1 +1,1 @@\n-<measure/>\n\\ No newline at end of file\n+<measure/>'
  );

  // Mid-file insertion with 0 context uses @@ -1,0 +2,1 @@
  assert.equal(
    buildUnifiedDiff('A\nB\n', 'A\nX\nB\n', 40, 0),
    '@@ -1,0 +2,1 @@\n+X'
  );

  // Two distant edits produce two separate @@ hunks, omitting middle untouched lines
  const origLines = Array.from({ length: 20 }, (_, i) => `line-${i + 1}`);
  const editLines = [...origLines];
  editLines[1] = 'line-2-edited';
  editLines[18] = 'line-19-edited';
  const diff = buildUnifiedDiff(origLines.join('\n') + '\n', editLines.join('\n') + '\n', 40, 1);
  const hunks = diff.match(/^@@ /gm) || [];
  assert.equal(hunks.length, 2);
  assert.match(diff, /^ line-1\n-line-2\n\+line-2-edited\n line-3/m);
  assert.match(diff, /^ line-18\n-line-19\n\+line-19-edited\n line-20/m);
  assert.doesNotMatch(diff, /line-10/);

  // Capping multi-hunk diff drops whole trailing hunks instead of cutting mid-hunk
  const cappedHunks = buildUnifiedDiff(origLines.join('\n') + '\n', editLines.join('\n') + '\n', 6, 1);
  assert.equal((cappedHunks.match(/^@@ /gm) || []).length, 1);
  assert.match(cappedHunks, /1 more hunk\(s\) omitted/);

  // maxLines truncation on single oversized hunk
  const bigOrig = Array.from({ length: 60 }, (_, i) => `old-${i}`).join('\n') + '\n';
  const bigEdit = Array.from({ length: 60 }, (_, i) => `new-${i}`).join('\n') + '\n';
  const truncated = buildUnifiedDiff(bigOrig, bigEdit, 12);
  assert.match(truncated, /more lines; use JSON export for full XML/);

  // Large fallback path (>200k cells) uses exact 1-char unified prefix
  const hugeOrig = Array.from({ length: 500 }, (_, i) => `a-${i}`).join('\n') + '\n';
  const hugeEdit = Array.from({ length: 500 }, (_, i) => `b-${i}`).join('\n') + '\n';
  const hugeDiff = buildUnifiedDiff(hugeOrig, hugeEdit, 20);
  assert.match(hugeDiff, /^@@ -1,500 \+1,500 @@\n-a-0/m);
  assert.match(hugeDiff, /more lines; use JSON export for full XML/);
});

test('validateMeiFragment rejects empty strings and surfaces DOMParser errors', () => {
  const { internals } = loadInternals();
  const { validateMeiFragment } = internals;

  assert.equal(validateMeiFragment('   \n  ').ok, false);
  assert.match(validateMeiFragment('').error, /Empty/);

  class FakeGoodParser {
    parseFromString(str) {
      assert.match(str, /^<section xmlns="http:\/\/www\.music-encoding\.org\/ns\/mei">/);
      assert.doesNotMatch(str, /xmlns:xml=/);
      return { querySelector: () => null };
    }
  }
  assert.deepEqual({ ...validateMeiFragment('<measure xml:id="m1"/>', FakeGoodParser) }, { ok: true, error: '' });

  class FakeBadParser {
    parseFromString() {
      return { querySelector: (sel) => (sel === 'parsererror' ? { textContent: 'Opening and ending tag mismatch' } : null) };
    }
  }
  const bad = validateMeiFragment('<measure></bad>', FakeBadParser);
  assert.equal(bad.ok, false);
  assert.match(bad.error, /tag mismatch/);
});

test('sanitizePrefs and parseImportPayload validate shapes, bare XML IDs like summary/grades, and reject bad types', () => {
  const { internals } = loadInternals();
  const { sanitizePrefs, parseImportPayload } = internals;

  const p = sanitizePrefs(
    { layout: 'bogus', scope: 'system', raw: 'shown', code: 'invalid', zoom: 'l' },
    { layout: 'side', scope: 'both', raw: 'hidden', code: 'dsl', zoom: 'm' }
  );
  assert.deepEqual({ ...p }, { layout: 'side', scope: 'system', raw: 'shown', code: 'dsl', zoom: 'l' });

  // v2 full payload
  const v2 = parseImportPayload({
    grades: { m1: { grade: 'pass', note: '' } },
    system_grades: { '1': { grade: 'minor', note: 'check' } },
    measure_mei_edits: { m1: '<measure/>' },
    system_mei_edits: {},
  });
  assert.equal(v2.grades.m1.grade, 'pass');
  assert.equal(v2.system_grades['1'].grade, 'minor');
  assert.equal(v2.measure_mei_edits.m1, '<measure/>');

  // v1 payload
  const v1 = parseImportPayload({ meta: {}, summary: {}, grades: { m2: { grade: 'major', note: 'pitch' } } });
  assert.equal(v1.grades.m2.grade, 'major');
  assert.deepEqual({ ...v1.system_grades }, {});

  // Bare grade maps, including XML IDs colliding with envelope keys like `summary` or `grades`
  const bareSummary = parseImportPayload({ summary: { grade: 'pass', note: 'ok' } });
  assert.equal(bareSummary.grades.summary.grade, 'pass');
  const bareGradesKey = parseImportPayload({ grades: { grade: 'minor', note: 'edge' } });
  assert.equal(bareGradesKey.grades.grades.grade, 'minor');

  // Legal XML ID `__proto__` survives JSON round-trip via null-prototype dictionaries
  const protoParsed = parseImportPayload(JSON.parse('{"grades":{"__proto__":{"grade":"pass","note":"legal"}}}'));
  assert.equal(Object.prototype.hasOwnProperty.call(protoParsed.grades, '__proto__'), true);
  assert.equal(JSON.parse(JSON.stringify(protoParsed.grades))['__proto__'].grade, 'pass');

  // Foreign page stem or unknown target keys are rejected when context is provided
  const ctx = { bsb_stem: 'bsb00023110_00082', validBarIds: new Set(['m1']), validSysIds: new Set(['1']) };
  assert.throws(
    () => parseImportPayload({ meta: { bsb_stem: 'bsb00023110_00099' }, system_grades: { '1': { grade: 'pass', note: '' } } }, ctx),
    /belongs to bsb00023110_00099/
  );
  assert.throws(
    () => parseImportPayload({ grades: { m999: { grade: 'pass', note: '' } } }, ctx),
    /unknown key/
  );

  // Invalid inputs & bad field types MUST throw (preventing silent state corruption)
  assert.throws(() => parseImportPayload(null), /object/);
  assert.throws(() => parseImportPayload([]), /object/);
  assert.throws(() => parseImportPayload('str'), /object/);
  assert.throws(() => parseImportPayload({ grades: ['not-obj'] }), /object/);
  assert.throws(() => parseImportPayload({ grades: { m1: { grade: 'pass', note: 123 } } }), /note must be a string/);
  assert.throws(() => parseImportPayload({ grades: { m1: { grade: 'bogus', note: '' } } }), /grade is invalid/);
  assert.throws(() => parseImportPayload({ measure_mei_edits: { m1: 42 } }), /XML string/);
});

/* ---------- Lightweight DOM Harness for End-to-End Workbench Wiring ---------- */
class MockClassList {
  constructor(initial = []) {
    this._set = new Set(initial);
  }
  add(...names) { names.forEach((n) => this._set.add(n)); }
  remove(...names) { names.forEach((n) => this._set.delete(n)); }
  contains(name) { return this._set.has(name); }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) { this._set.delete(name); return false; }
      this._set.add(name); return true;
    }
    if (force) this._set.add(name);
    else this._set.delete(name);
    return Boolean(force);
  }
}

class MockElement {
  constructor(tag, { id = '', classes = [], dataset = {}, attrs = {}, value = '' } = {}) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.classList = new MockClassList(classes);
    this.dataset = { ...dataset };
    this.attrs = { ...attrs };
    this.children = [];
    this.parent = null;
    this.listeners = new Map();
    this.textContent = '';
    this.innerHTML = '';
    this.value = value;
    this.className = '';
    this.open = false;
  }
  append(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async dispatch(type, extra = {}) {
    const evt = { target: this, ...extra };
    for (const fn of this.listeners.get(type) || []) {
      await fn(evt);
    }
  }
  focus() {}
  select() {}
  matches(sel) {
    const parts = sel.match(/(\.[A-Za-z0-9_-]+|\[[^\]]+\]|#[A-Za-z0-9_-]+|[a-zA-Z]+)/g) || [];
    for (const part of parts) {
      if (part.startsWith('.')) {
        if (!this.classList.contains(part.slice(1))) return false;
      } else if (part.startsWith('#')) {
        if (this.id !== part.slice(1)) return false;
      } else if (part.startsWith('[')) {
        const m = /^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(part);
        if (!m) return false;
        const [, attr, expected] = m;
        if (attr.startsWith('data-')) {
          const camel = attr.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
          const actual = this.dataset[camel];
          if (expected === undefined) {
            if (actual === undefined) return false;
          } else if (actual !== expected) {
            return false;
          }
        } else {
          const actual = this.attrs[attr];
          if (expected === undefined ? actual === undefined : actual !== expected) return false;
        }
      } else if (this.tagName !== part.toUpperCase()) {
        return false;
      }
    }
    return true;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.matches(sel)) return cur;
      cur = cur.parent;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch.matches(sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

test('workbench DOM wiring handles atomic import rollback, empty-string edit, overlap warning, collapse retention, and shortcuts', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));

  for (const id of ['stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-acc', 'copy-status']) {
    body.append(new MockElement('span', { id }));
  }
  body.append(new MockElement('button', { id: 'toggle-raw-btn' }));
  const filterSelect = body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  const copyFormat = body.append(new MockElement('select', { id: 'copy-format', value: 'text' }));
  const exportText = body.append(new MockElement('textarea', { id: 'export-text' }));
  const importInput = body.append(new MockElement('input', { id: 'import-input' }));

  const layoutSeg = body.append(new MockElement('div', { classes: ['seg'], dataset: { setting: 'layout' } }));
  const layoutSideBtn = layoutSeg.append(new MockElement('button', { dataset: { val: 'side' } }));

  const scopeSeg = body.append(new MockElement('div', { classes: ['seg'], dataset: { setting: 'scope' } }));
  const scopeBothBtn = scopeSeg.append(new MockElement('button', { dataset: { val: 'both' } }));
  const scopeSysBtn = scopeSeg.append(new MockElement('button', { dataset: { val: 'system' } }));
  const scopeMeasBtn = scopeSeg.append(new MockElement('button', { dataset: { val: 'measures' } }));

  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
  }));
  const sysBadge = sec1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { sysEditedBadge: '' } }));
  sec1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { sysGrade: 'pass' } }));
  const passAllBtn = sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  const toggleBarsBtn = sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));

  const sysDrawer = sec1.append(new MockElement('div', {
    classes: ['code-drawer'],
    dataset: { targetKind: 'system', targetId: '1' },
  }));
  sysDrawer.append(new MockElement('pre', { dataset: { meiView: '' } }));
  const sysEditor = sysDrawer.append(new MockElement('textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } }));
  const sysEditBtn = sysDrawer.append(new MockElement('button', { dataset: { action: 'toggle-edit' } }));
  const sysResetBtn = sysDrawer.append(new MockElement('button', { classes: ['is-hidden'], dataset: { action: 'reset-mei' } }));
  sysDrawer.append(new MockElement('button', { dataset: { action: 'expand-mei' } }));
  sysDrawer.append(new MockElement('button', { dataset: { action: 'copy-mei' } }));
  const sysStatus = sysDrawer.append(new MockElement('span', { dataset: { xmlStatus: '' } }));

  const card1 = sec1.append(new MockElement('article', {
    classes: ['bar-card'],
    dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
  }));
  const barEditedBadge = card1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { editedBadge: '' } }));
  card1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { grade: 'pass' } }));
  const minorBtn = card1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { grade: 'minor' } }));
  const barNote = card1.append(new MockElement('textarea', { classes: ['bar-note'] }));

  const drawer1 = card1.append(new MockElement('div', {
    classes: ['code-drawer'],
    dataset: { targetKind: 'measure', targetId: 'm1' },
  }));
  const meiView1 = drawer1.append(new MockElement('pre', { dataset: { meiView: '' } }));
  const meiEditor1 = drawer1.append(new MockElement('textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } }));
  const editBtn1 = drawer1.append(new MockElement('button', { dataset: { action: 'toggle-edit' } }));
  const resetBtn1 = drawer1.append(new MockElement('button', { classes: ['is-hidden'], dataset: { action: 'reset-mei' } }));
  drawer1.append(new MockElement('button', { dataset: { action: 'expand-mei' } }));
  drawer1.append(new MockElement('button', { dataset: { action: 'copy-mei' } }));
  const status1 = drawer1.append(new MockElement('span', { dataset: { xmlStatus: '' } }));

  const stateKey = 'ddt-01-review-v2:bsb00023110_00082:review_test';
  const storage = new Map([
    ['ddt-01-3pane-review:bsb00023110_00082:review_test', JSON.stringify({ m1: { grade: 'pass', note: 'legacy note' } })],
  ]);
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };
  const docListeners = new Map();
  const doc = {
    body,
    getElementById: (id) => root.querySelector('#' + id),
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    addEventListener: (type, fn) => {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatchKey: (key, extra = {}) => {
      const evt = { key, target: body, ctrlKey: false, metaKey: false, altKey: false, ...extra };
      for (const fn of docListeners.get('keydown') || []) fn(evt);
    },
  };
  const alerts = [];
  class MockDOMParser {
    parseFromString(str) {
      const bad = str.includes('<broken');
      return { querySelector: () => (bad ? { textContent: 'unclosed tag' } : null) };
    }
  }

  loadInternals({
    document: doc,
    localStorage,
    DOMParser: MockDOMParser,
    alert: (msg) => alerts.push(msg),
    __REVIEW_META__: {
      review_id: 'review_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1">\n  <note pname="c"/>\n</measure>' },
      measures: { m1: '<measure xml:id="m1" n="1">\n  <note pname="c"/>\n</measure>' },
    },
  });

  // 1. Legacy v1 localStorage grade migrated cleanly
  assert.equal(card1.dataset.grade, 'pass');
  assert.equal(doc.getElementById('stat-pass').textContent, 'Pass: 1');
  assert.match(exportText.value, /legacy note/);

  // 2. Failed/foreign JSON import MUST NOT overwrite state OR rewind edits made while file is reading
  barNote.value = 'precious human note';
  await barNote.dispatch('input');
  const savedBeforeImport = storage.get(stateKey);
  let resolveSlowFile;
  const slowPromise = new Promise((r) => { resolveSlowFile = r; });
  importInput.files = [{ text: () => slowPromise }];
  const pendingImport = importInput.dispatch('change');
  // User edits barNote while the file is still being read
  barNote.value = 'newer note during async read';
  await barNote.dispatch('input');
  const savedDuringRead = storage.get(stateKey);
  assert.notEqual(savedDuringRead, savedBeforeImport);
  resolveSlowFile(JSON.stringify({ grades: { m1: { grade: 'pass', note: 12345 } } }));
  await pendingImport;
  assert.equal(alerts.length, 1);
  assert.match(alerts[0], /note must be a string/);
  assert.equal(storage.get(stateKey), savedDuringRead);
  assert.equal(barNote.value, 'newer note during async read');

  // Foreign-page envelope is rejected before touching System 1
  importInput.files = [{
    text: async () => JSON.stringify({
      meta: { bsb_stem: 'bsb00023110_00099' },
      system_grades: { '1': { grade: 'major', note: 'wrong page' } },
      system_mei_edits: { '1': '<measure/>' },
    }),
  }];
  await importInput.dispatch('change');
  assert.equal(alerts.length, 2);
  assert.match(alerts[1], /belongs to bsb00023110_00099/);
  assert.equal(storage.get(stateKey), savedDuringRead);

  // 3. Clearing MEI editor to empty string `""` still registers as edited in export & modified filter
  barNote.value = '';
  await barNote.dispatch('input');
  await editBtn1.dispatch('click');
  meiEditor1.value = '';
  await meiEditor1.dispatch('input');
  assert.equal(doc.getElementById('stat-edits').textContent, 'MEI Edits: 1');
  assert.match(status1.textContent, /Empty MEI fragment/);
  assert.match(exportText.value, /\[MEI EDITED\]/);
  assert.match(exportText.value, /-  <note pname="c"\/>/);
  filterSelect.value = 'modified';
  await filterSelect.dispatch('change');
  assert.equal(card1.classList.contains('is-hidden'), false);

  // 4. Overlapping system + measure edits flag conflict in stats, status, text export, and JSON payload
  meiEditor1.value = '<measure xml:id="m1" n="1">\n  <note pname="d"/>\n</measure>';
  await meiEditor1.dispatch('input');
  await sysEditBtn.dispatch('click');
  sysEditor.value = '<measure xml:id="m1" n="1">\n  <note pname="e"/>\n</measure>';
  await sysEditor.dispatch('input');
  assert.match(doc.getElementById('stat-edits').textContent, /MEI Edits: 2 \(⚠ overlap\)/);
  assert.match(sysStatus.textContent, /overlaps bar edit/);
  assert.match(status1.textContent, /overlaps System 1 edit/);
  assert.match(exportText.value, /WARNING: Overlapping system \+ measure MEI edits/);
  assert.match(exportText.value, /\[CONFLICT: overlaps bar edits m\.1\]/);
  copyFormat.value = 'json';
  await copyFormat.dispatch('change');
  const payload = JSON.parse(exportText.value);
  assert.equal(payload.overlapping_mei_edits.length, 1);
  assert.equal(payload.overlapping_mei_edits[0].bars[0].bar_id, 'm1');
  copyFormat.value = 'text';
  await copyFormat.dispatch('change');

  // Reset both editors -> filter=modified hides card1 cleanly
  await sysResetBtn.dispatch('click');
  await resetBtn1.dispatch('click');
  assert.equal(barEditedBadge.classList.contains('is-hidden'), true);
  assert.equal(sysBadge.classList.contains('is-hidden'), true);
  assert.equal(card1.classList.contains('is-hidden'), true);
  assert.match(meiView1.innerHTML, /pname="c"/);

  // 5. Per-system bar collapse choice is preserved when Layout changes (not wiped by non-scope prefs!)
  filterSelect.value = 'all';
  await filterSelect.dispatch('change');
  await scopeMeasBtn.dispatch('click');
  await toggleBarsBtn.dispatch('click');
  assert.equal(sec1.classList.contains('force-bars-closed'), true);
  assert.equal(toggleBarsBtn.getAttribute('aria-expanded'), 'false');
  await layoutSideBtn.dispatch('click');
  assert.equal(body.dataset.layout, 'side');
  assert.equal(sec1.classList.contains('force-bars-closed'), true);
  assert.equal(toggleBarsBtn.getAttribute('aria-expanded'), 'false');

  // Changing Scope resets per-system overrides
  await scopeBothBtn.dispatch('click');
  assert.equal(sec1.classList.contains('force-bars-closed'), false);
  assert.equal(toggleBarsBtn.getAttribute('aria-expanded'), 'true');

  // 6. System-Wide filter bubble-up + Pass-all + keyboard shortcuts
  await minorBtn.dispatch('click');
  await scopeSysBtn.dispatch('click');
  filterSelect.value = 'issues';
  await filterSelect.dispatch('change');
  assert.equal(sec1.classList.contains('is-hidden'), false);
  await passAllBtn.dispatch('click');
  assert.equal(card1.dataset.grade, 'pass');
  assert.equal(sec1.dataset.sysGrade, 'pass');

  doc.dispatchKey('l');
  assert.equal(body.dataset.layout, 'stacked');
  doc.dispatchKey('r');
  assert.equal(body.dataset.raw, 'shown');
  doc.dispatchKey('c');
  assert.equal(body.dataset.code, 'both');
  doc.dispatchKey('l', { target: { tagName: 'TEXTAREA' } });
  assert.equal(body.dataset.layout, 'stacked');
});
