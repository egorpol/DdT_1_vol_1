import nodeTest from 'node:test';

const roundTripFixture = process.argv[2] === '--legacy-export-fixture';
const test = roundTripFixture ? () => {} : nodeTest;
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
  assert.equal(typeof internals.normalizeBounds, 'function');
  assert.equal(typeof internals.clampZoneRect, 'function');
  assert.equal(typeof internals.applyZoneDrag, 'function');
  assert.equal(typeof internals.computeNeighborSnap, 'function');
  assert.equal(typeof internals.allocateCustomZoneId, 'function');
  assert.equal(typeof internals.reconcileSavedState, 'function');
  assert.equal(typeof internals.accumulateDwellSeconds, 'function');
  assert.equal(typeof internals.checkTargetStaleness, 'function');
  assert.equal(typeof internals.evaluateNoteBlocking, 'function');
  assert.equal(typeof internals.normalizeGradeRecord, 'function');
  assert.equal(typeof internals.hashMeiText, 'function');
  assert.equal(typeof internals.formatZoneXml, 'function');
  assert.equal(typeof internals.buildZoneDiffs, 'function');
  assert.equal(typeof internals.parseImportPayload, 'function');
  assert.equal(WORKBENCH_SRC.toLowerCase().includes('</script'), false);
});

test('highlightMeiXml handles event tags, attr whitespace, quoted lookalikes, unclosed comments, and bare <', () => {
  const { internals } = loadInternals();
  const { highlightMeiXml } = internals;

  assert.match(highlightMeiXml(''), /No MEI XML/);

  const xml = [
    '<!-- <note xml:id="ignored"/> -->',
    '<measure xml:id="m1" n="1" facs="#zone_1">',
    '  <note xml:id="n1" pname="c" oct="4" data-startid="#nope" label=\'startid="#fake"\'>',
    '    <verse><syl wordpos="i">Chri</syl></verse>',
    '  </note>',
    '  <tie xml:id="t1" startid = \'#n1\' endid="#n2" plist="#n1 #n2"/>',
    '</measure>',
  ].join('\n');
  const html = highlightMeiXml(xml);

  // Full-element `.x-el` wrappers surround both nested and self-closing xml:id elements
  assert.match(html, /<span class="x-el" data-mei-id="m1">&lt;measure/);
  assert.match(html, /<span class="x-el" data-mei-id="n1">&lt;note[\s\S]*?&lt;\/note&gt;<\/span>/);
  assert.match(html, /<span class="x-el" data-mei-id="t1"><span class="x-tag-ev">&lt;tie<\/span>[\s\S]*?&gt;<\/span><\/span>/);
  // facs="#zone_1" is cross-linked
  assert.match(html, /<span class="x-attr-align">facs<\/span>="<span class="mei-id-ref" data-ref="zone_1">#zone_1<\/span>"/);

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
    { layout: 'bogus', scope: 'system', raw: 'shown', code: 'invalid', zoom: 'l', zones: 'bogus' },
    { layout: 'side', scope: 'both', raw: 'hidden', code: 'dsl', zoom: 'm', zones: 'edit' }
  );
  assert.deepEqual({ ...p }, { layout: 'side', scope: 'system', raw: 'shown', code: 'dsl', zoom: 'l', zones: 'edit' });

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
  assert.throws(() => parseImportPayload({}), /empty/);
  assert.deepEqual({ ...parseImportPayload({ grades: {} }).grades }, {});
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
  get parentElement() { return this.parent; }
  appendChild(child) { return this.append(child); }
  replaceChildren(...children) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    for (const child of children) this.append(child);
  }
  remove() {
    this.parent.children = this.parent.children.filter((child) => child !== this);
    this.parent = null;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === 'class') this.classList = new MockClassList(v.split(' '));
    if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
  }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async dispatch(type, extra = {}) {
    const evt = { type, target: this, currentTarget: this, preventDefault() {}, ...extra };
    for (const fn of this.listeners.get(type) || []) {
      await fn(evt);
    }
  }
  async click() { this.clicks = (this.clicks || 0) + 1; await this.dispatch('click'); }
  focus(options) { (this.focusCalls ||= []).push(options); }
  scrollIntoView(options) { this.scrolled = options; }
  setSelectionRange(start, end) { this.selection = [start, end]; }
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
    const tokens = sel.trim().split(/\s+/).filter((t) => t !== '>');
    const leafSel = tokens[tokens.length - 1];
    const ancSels = tokens.slice(0, -1);
    const out = [];
    const matchesChain = (node) => {
      if (!node.matches(leafSel)) return false;
      let cur = node.parent;
      for (let i = ancSels.length - 1; i >= 0; i--) {
        while (cur && !cur.matches(ancSels[i])) cur = cur.parent;
        if (!cur) return false;
        cur = cur.parent;
      }
      return true;
    };
    const walk = (node) => {
      for (const ch of node.children) {
        if (matchesChain(ch)) out.push(ch);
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
  assert.equal(doc.getElementById('stat-pass').textContent, 'Pass: 0');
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
  assert.match(sysStatus.textContent, /overlaps bar edit/);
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
  assert.equal(card1.dataset.grade, 'minor');
  assert.equal(sec1.dataset.sysGrade, '');
  assert.equal(passAllBtn.textContent, '✓ 0 ungraded');
  assert.equal(passAllBtn.disabled, true);

  doc.dispatchKey('l');
  assert.equal(body.dataset.layout, 'stacked');
  doc.dispatchKey('r');
  assert.equal(body.dataset.raw, 'shown');
  doc.dispatchKey('c');
  assert.equal(body.dataset.code, 'both');
  doc.dispatchKey('z');
  assert.equal(body.dataset.zones, 'edit');
  doc.dispatchKey('z');
  assert.equal(body.dataset.zones, 'off');
  doc.dispatchKey('z');
  assert.equal(body.dataset.zones, 'view');
  doc.dispatchKey('l', { target: { tagName: 'TEXTAREA' } });
  assert.equal(body.dataset.layout, 'stacked');
});

test('zone geometry, neighbor snapping, XML diffs, and strict v3 zone_edits/facs_links import validation', () => {
  const { internals } = loadInternals();
  const {
    clampZoneRect,
    applyZoneDrag,
    computeNeighborSnap,
    formatZoneXml,
    buildZoneDiffs,
    parseImportPayload,
  } = internals;

  const bounds = { width: 1000, height: 800 };

  // Clamping handles reversed corners, negatives, minSize, and page bounds
  assert.deepEqual(
    { ...clampZoneRect({ ulx: -20, uly: 795, lrx: 10, lry: 798 }, bounds, 20) },
    { ulx: 0, uly: 780, lrx: 20, lry: 800 }
  );

  // Move preserves exact width & height when clamped against right/bottom edge
  const orig = { ulx: 200, uly: 100, lrx: 500, lry: 300 };
  assert.deepEqual({ ...applyZoneDrag(orig, 'move', 700, 600, bounds) }, { ulx: 700, uly: 600, lrx: 1000, lry: 800 });
  assert.deepEqual({ ...applyZoneDrag(orig, 'move', -400, -400, bounds) }, { ulx: 0, uly: 0, lrx: 300, lry: 200 });

  // 8-handle resize clamps against opposite edge (minSize=20) and bounds
  assert.deepEqual({ ...applyZoneDrag(orig, 'nw', 400, 250, bounds, 20) }, { ulx: 480, uly: 280, lrx: 500, lry: 300 });
  assert.deepEqual({ ...applyZoneDrag(orig, 'se', 800, 900, bounds, 20) }, { ulx: 200, uly: 100, lrx: 1000, lry: 800 });

  // Neighbor barline snapping adjusts adjacent box in same system within tolerance
  const activeZones = [
    { zone_id: 'z1', ulx: 100, uly: 100, lrx: 400, lry: 300, system: 1 },
    { zone_id: 'z2', ulx: 390, uly: 105, lrx: 700, lry: 295, system: 1 },
    { zone_id: 'z3', ulx: 100, uly: 400, lrx: 400, lry: 600, system: 2 },
  ];
  const dragged = applyZoneDrag(activeZones[0], 'e', 30, 0, bounds);
  const snap = computeNeighborSnap(activeZones, 'z1', 'e', activeZones[0], dragged, bounds, 80, 20);
  assert.equal(snap.zone_id, 'z2');
  assert.deepEqual({ ...snap.rect }, { ulx: 420, uly: 105, lrx: 700, lry: 295 });
  // Vertical handle does not snap horizontal neighbors
  assert.equal(computeNeighborSnap(activeZones, 'z1', 's', activeZones[0], dragged, bounds), null);

  // Zone XML formatting and unified diff builder
  assert.equal(
    formatZoneXml({ zone_id: 'z1', ulx: 10, uly: 20, lrx: 300, lry: 400 }),
    '<zone xml:id="z1" type="measure" ulx="10" uly="20" lrx="300" lry="400"/>'
  );
  const diff = buildZoneDiffs(
    {
      z1: { zone_id: 'z1', ulx: 100, uly: 100, lrx: 400, lry: 300 },
      z2: { zone_id: 'z2', ulx: 400, uly: 100, lrx: 700, lry: 300 },
    },
    {
      z1: { action: 'update', ulx: 110, uly: 100, lrx: 420, lry: 300 },
      z2: { action: 'delete' },
      zone_custom_1: { action: 'add', ulx: 420, uly: 100, lrx: 710, lry: 300 },
    },
    { m1: 'z1', m2: 'z2' },
    { m2: 'zone_custom_1' }
  );
  assert.match(diff, /-<zone xml:id="z1" type="measure" ulx="100" uly="100" lrx="400" lry="300"\/>/);
  assert.match(diff, /\+<zone xml:id="z1" type="measure" ulx="110" uly="100" lrx="420" lry="300"\/>/);
  assert.match(diff, /-<zone xml:id="z2"/);
  assert.match(diff, /\+<zone xml:id="zone_custom_1"/);
  assert.match(diff, /-<measure xml:id="m2" facs="#z2">/);
  assert.match(diff, /\+<measure xml:id="m2" facs="#zone_custom_1">/);

  // v3 import validation: accepts valid zone_edits + facs_links pointing to added zone
  const ctx = {
    bsb_stem: 'bsb00023110_00082',
    validBarIds: new Set(['m1', 'm2']),
    validSysIds: new Set(['1']),
    validZoneIds: new Set(['z1', 'z2']),
    surfaceBounds: bounds,
  };
  const ok = parseImportPayload({
    zone_edits: {
      z1: { action: 'update', ulx: 110, uly: 100, lrx: 420, lry: 300 },
      z2: { action: 'delete' },
      zone_custom_1: { action: 'add', ulx: 420, uly: 100, lrx: 710, lry: 300 },
    },
    facs_links: { m2: '#zone_custom_1' },
  }, ctx);
  assert.equal(ok.zone_edits.z1.ulx, 110);
  assert.equal(ok.zone_edits.z2.action, 'delete');
  assert.equal(ok.facs_links.m2, 'zone_custom_1');

  // Negative controls: reject unknown/duplicate/out-of-bounds zones, coerced non-numbers, empty validZoneIds, and links to deleted zones
  assert.throws(() => parseImportPayload({ zone_edits: { z999: { action: 'update', ulx: 0, uly: 0, lrx: 100, lry: 100 } } }, ctx), /unknown zone/);
  assert.throws(() => parseImportPayload({ zone_edits: { z1: { action: 'add', ulx: 0, uly: 0, lrx: 100, lry: 100 } } }, ctx), /already-existing/);
  assert.throws(() => parseImportPayload({ zone_edits: { z1: { action: 'update', ulx: 500, uly: 0, lrx: 400, lry: 100 } } }, ctx), /invalid box bounds/);
  assert.throws(() => parseImportPayload({ zone_edits: { z1: { action: 'update', ulx: 0, uly: 0, lrx: 1500, lry: 100 } } }, ctx), /exceeds surface bounds/);
  assert.throws(() => parseImportPayload({ zone_edits: { z1: { action: 'update', ulx: null, uly: false, lrx: '150', lry: [200] } } }, ctx), /finite JSON number/);
  assert.throws(
    () => parseImportPayload({ zone_edits: { z1: { action: 'update', ulx: 0, uly: 0, lrx: 100, lry: 100 } } }, { ...ctx, validZoneIds: new Set() }),
    /unknown zone/
  );
  assert.throws(() => parseImportPayload({
    zone_edits: { z2: { action: 'delete' } },
    facs_links: { m2: 'z2' },
  }, ctx), /unavailable zone/);

  // Non-zero surface origin bounds are enforced in clampZoneRect, applyZoneDrag, and parseImportPayload
  const shiftedBounds = { ulx: 100, uly: 50, lrx: 1100, lry: 850 };
  assert.deepEqual(
    { ...clampZoneRect({ ulx: 20, uly: 10, lrx: 200, lry: 200 }, shiftedBounds, 20) },
    { ulx: 100, uly: 50, lrx: 200, lry: 200 }
  );
  assert.throws(
    () => parseImportPayload({ zone_edits: { z1: { action: 'update', ulx: 50, uly: 60, lrx: 200, lry: 200 } } }, { ...ctx, surfaceBounds: shiftedBounds }),
    /exceeds surface bounds/
  );

  // Page-scoped custom zone IDs avoid collisions across pages, split-canon units, and existing MEI IDs
  const { allocateCustomZoneId, reconcileSavedState } = internals;
  const p1Id = allocateCustomZoneId('surface_p25', new Set(['zone_custom_surface_p25_1']));
  const p2Id = allocateCustomZoneId('surface_p26', new Set([p1Id]));
  assert.equal(p1Id, 'zone_custom_surface_p25_2');
  assert.equal(p2Id, 'zone_custom_surface_p26_1');
  assert.notEqual(p1Id, p2Id);
  const c3Id = allocateCustomZoneId('part1_14_canon_03_surface_00098', new Set());
  const c4Id = allocateCustomZoneId('part1_14_canon_04_surface_00098', new Set());
  assert.notEqual(c3Id, c4Id);

  // Split-canon unit_id mismatch is rejected even when bsb_stem matches
  assert.throws(
    () => parseImportPayload(
      { meta: { bsb_stem: 'bsb00023110_00098', unit_id: 'part1_14_canon_03' }, system_grades: { '1': { grade: 'pass', note: '' } } },
      { ...ctx, bsb_stem: 'bsb00023110_00098', unit_id: 'part1_14_canon_04' }
    ),
    /belongs to unit part1_14_canon_03/
  );

  // Reconciling localStorage after a regenerated dashboard drops already-applied zone edits while keeping grades
  const reconciled = reconcileSavedState(
    {
      grades: { m1: { grade: 'pass', note: 'keep' } },
      system_grades: {},
      measure_mei_edits: {},
      system_mei_edits: {},
      zone_edits: {
        z_added_now_present: { action: 'add', ulx: 10, uly: 20, lrx: 100, lry: 200 },
        z_deleted_already_gone: { action: 'delete' },
        z_still_pending: { action: 'update', ulx: 50, uly: 50, lrx: 250, lry: 250 },
      },
      facs_links: {
        m1: 'z_added_now_present',
      },
    },
    {
      origZones: {
        z_added_now_present: { zone_id: 'z_added_now_present', ulx: 10, uly: 20, lrx: 100, lry: 200 },
        z_still_pending: { zone_id: 'z_still_pending', ulx: 40, uly: 50, lrx: 250, lry: 250 },
      },
      origFacsLinks: { m1: 'z_added_now_present' },
      validBarIds: new Set(['m1']),
      validSysIds: new Set(['1']),
    }
  );
  assert.equal(reconciled.grades.m1.note, 'keep');
  assert.equal('z_added_now_present' in reconciled.zone_edits, false);
  assert.equal('z_deleted_already_gone' in reconciled.zone_edits, false);
  assert.equal(reconciled.zone_edits.z_still_pending.ulx, 50);
  assert.equal('m1' in reconciled.facs_links, false);
});

test('selecting an unlinked measure clears previously selected zone in Zone Inspector', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  for (const id of ['stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-zones', 'stat-acc', 'copy-status', 'sync-status', 'zone-active-id']) {
    body.append(new MockElement('span', { id }));
  }
  const zoneToolbar = body.append(new MockElement('div', { id: 'zone-toolbar', classes: ['is-hidden'] }));
  const ulxInput = zoneToolbar.append(new MockElement('input', { id: 'zone-ulx' }));
  const delBtn = zoneToolbar.append(new MockElement('button', { id: 'zone-delete-btn' }));
  body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  body.append(new MockElement('textarea', { id: 'export-text' }));

  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'mm. 1–2', flagged: '0', kb: '0', events: '0' },
  }));
  sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));

  const makeCard = (mid, mn) => {
    const card = sec1.append(new MockElement('article', {
      classes: ['bar-card'],
      dataset: { barId: mid, measureN: mn, system: '1', flagged: '0', kb: '0', events: '0' },
    }));
    card.append(new MockElement('textarea', { classes: ['bar-note'] }));
    const dr = card.append(new MockElement('div', { classes: ['code-drawer'], dataset: { targetKind: 'measure', targetId: mid } }));
    const pre = dr.append(new MockElement('pre', { dataset: { meiView: '' } }));
    const refSpan = pre.append(new MockElement('span', { classes: ['mei-id-ref'], dataset: { ref: mid } }));
    dr.append(new MockElement('textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } }));
    dr.append(new MockElement('button', { dataset: { action: 'toggle-edit' } }));
    dr.append(new MockElement('button', { classes: ['is-hidden'], dataset: { action: 'reset-mei' } }));
    dr.append(new MockElement('button', { dataset: { action: 'expand-mei' } }));
    dr.append(new MockElement('button', { dataset: { action: 'copy-mei' } }));
    dr.append(new MockElement('span', { dataset: { xmlStatus: '' } }));
    return { dr, refSpan };
  };
  const c1 = makeCard('m1', '1');
  const c2 = makeCard('m2', '2');

  const doc = {
    body,
    getElementById: (id) => root.querySelector('#' + id),
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    addEventListener: () => {},
  };
  loadInternals({
    document: doc,
    localStorage: { getItem: () => null, setItem: () => {} },
    __REVIEW_META__: {
      review_id: 'unlink_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 2,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'edit' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1" facs="#z1"/><measure xml:id="m2" n="2"/>' },
      measures: { m1: '<measure xml:id="m1" n="1" facs="#z1"/>', m2: '<measure xml:id="m2" n="2"/>' },
    },
    __REVIEW_FACS_DATA__: {
      surface_id: 'surface_1',
      has_facsimile: true,
      surface_bounds: { ulx: 0, uly: 0, lrx: 1000, lry: 800 },
      width: 1000,
      height: 800,
      zones: [{ zone_id: 'z1', ulx: 10, uly: 20, lrx: 200, lry: 200, measure_id: 'm1', measure_n: '1', system: 1 }],
      measures: [
        { measure_id: 'm1', measure_n: '1', system: 1, facs_zone_id: 'z1' },
        { measure_id: 'm2', measure_n: '2', system: 1, facs_zone_id: '' },
      ],
    },
  });

  // Pin m1 (linked to z1) -> Zone Inspector selects z1
  await c1.dr.dispatch('click', { target: c1.refSpan });
  assert.equal(doc.getElementById('zone-active-id').textContent, 'z1');
  assert.equal(ulxInput.value, '10');
  assert.equal(delBtn.disabled, false);

  // Pin m2 (unlinked!) -> Zone Inspector MUST clear z1 and disable Reset/Delete
  await c2.dr.dispatch('click', { target: c2.refSpan });
  assert.match(doc.getElementById('zone-active-id').textContent, /Select a box/);
  assert.equal(ulxInput.value, '');
  assert.equal(delBtn.disabled, true);
});

const STATE_KEY = 'ddt-01-review-v2:fixture:fixture';
const PREFS_KEY = 'ddt-01-review-v2-prefs';

function fixture({
  storage = new Map(), scope = 'both', zones = 'view', confirm, failSave = false, originals,
  measureGroups = [['m1', 'm2', 'm3', 'm4'], ['m5']],
  globals = {},
} = {}) {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const $ = (id) => root.querySelector('#' + id);
  const el = (parent, tag, options) => parent.append(new MockElement(tag, options));
  for (const [tag, id] of [
    ['div', 'inspector-row'], ['div', 'sync-status'], ['span', 'save-status'], ['span', 'filter-count'],
    ['span', 'stat-sys'], ['select', 'filter-select'], ['select', 'copy-format'], ['textarea', 'export-text'],
    ['button', 'show-all-btn'], ['button', 'import-btn'], ['input', 'import-input'], ['button', 'export-btn'],
    ['div', 'filter-empty-state'], ['div', 'stale-drafts-banner'], ['button', 'keep-stale-drafts-btn'],
    ['button', 'discard-stale-drafts-btn'], ['textarea', 'cli-handoff-cmd'], ['div', 'zone-toolbar'],
  ]) el(body, tag, { id });
  $('filter-select').value = 'all';
  $('copy-format').value = 'json';
  el($('stale-drafts-banner'), 'span', { dataset: { staleDraftsText: '' } });
  for (const [tag, id] of [
    ['input', 'zone-ulx'], ['button', 'zone-undo-btn'], ['button', 'zone-draw-btn'],
    ['select', 'zone-measure-select'], ['span', 'zone-active-id'], ['span', 'zone-integrity-badge'],
  ]) el($('zone-toolbar'), tag, { id });

  const overlay = el(body, 'svg', { classes: ['facs-zones-svg'], dataset: { facsScope: 'page' } });
  overlay.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 100 });

  const buildDrawer = (item, kind, id) => {
    const pane = el(item, 'figure', { classes: ['pane-edited'] });
    const badge = el(pane, 'span', { classes: ['is-hidden'], dataset: { staleSvgBadge: '' } });
    const drawer = el(item, 'div', { classes: ['code-drawer'], dataset: { targetKind: kind, targetId: id } });
    const view = el(drawer, 'pre', { dataset: { meiView: '' } });
    const editor = el(drawer, 'textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } });
    const status = el(drawer, 'span', { dataset: { xmlStatus: '' } });
    const button = (action) => el(drawer, 'button', { dataset: { action } });
    button('copy-mei');
    return { drawer, pane, badge, view, editor, status, edit: button('toggle-edit'), reset: button('reset-mei'), expand: button('expand-mei') };
  };

  const systems = [];
  const cards = {};
  const orig = { systems: {}, measures: {} };
  const measureInfo = [];
  for (const [index, mids] of measureGroups.entries()) {
    const sn = String(index + 1);
    const item = el(body, 'section', { classes: ['system-block'], dataset: { system: sn, barRange: 'fixture' } });
    const bulk = el(item, 'button', { dataset: { action: 'pass-all-bars' } });
    el(item, 'button', { dataset: { action: 'toggle-sys-bars' } });
    const note = el(item, 'textarea', { classes: ['sys-note'] });
    const conflict = el(item, 'span', { dataset: { sysConflictBadge: '' } });
    systems.push({ item, bulk, note, conflict, ...buildDrawer(item, 'system', sn) });
    orig.systems[sn] = '';
    for (const [barIndex, mid] of mids.entries()) {
      const mn = String(barIndex + 1);
      const itemCard = el(item, 'article', {
        classes: ['bar-card'], dataset: { barId: mid, measureN: mn, system: sn, flagged: barIndex < 3 ? '1' : '0' },
      });
      const note = el(itemCard, 'textarea', { classes: ['bar-note'] });
      cards[mid] = { item: itemCard, note, ...buildDrawer(itemCard, 'measure', mid) };
      orig.measures[mid] = '<measure xml:id="' + mid + '"><note xml:id="n.1" /></measure>';
      orig.systems[sn] += orig.measures[mid];
      measureInfo.push({ measure_id: mid, measure_n: mn, system: Number(sn),
        facs_zone_id: { m1: 'z1', m2: 'z2' }[mid] || '' });
    }
  }

  const score = el(systems[0].pane, 'svg', { classes: ['verovio-svg'], dataset: { vrvKind: 'system', system: '1' } });
  const scoreMeasure = el(score, 'g', { classes: ['measure'], dataset: { meiId: measureGroups[0][0] } });
  const scoreNote = el(scoreMeasure, 'g', { dataset: { meiId: 'n.1' } });
  const doc = {
    body,
    getElementById: $,
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    createElement: (tag) => {
      const item = new MockElement(tag);
      if (tag === 'a') item.click = () => { doc.downloaded = item.download; };
      return item;
    },
    createElementNS: (_, tag) => new MockElement(tag),
    addEventListener: (type, cb) => root.addEventListener(type, cb),
  };
  const windowListeners = new Map();
  loadInternals({
    document: doc,
    innerHeight: 600,
    addEventListener: (type, cb) => windowListeners.set(type, cb),
    confirm,
    setTimeout: () => 1,
    localStorage: {
      getItem: (key) => storage.get(key) || null,
      setItem: (key, value) => {
        if (failSave && key === STATE_KEY) throw new Error('Storage quota');
        storage.set(key, value);
      },
    },
    __REVIEW_META__: {
      bsb_stem: 'fixture', review_id: 'fixture', workbench_version: 3,
      defaults: { scope, zones, code: 'mei' },
      render_mode: 'work', edited_mei_rel: "a'b.mei", surface_index: 2,
    },
    __REVIEW_ORIG_MEI__: originals || orig,
    __REVIEW_FACS_DATA__: {
      surface_id: 'fixture', has_facsimile: true, width: 1000, height: 1000,
      zones: [
        { zone_id: 'z1', ulx: 100, uly: 100, lrx: 250, lry: 300, system: 1 },
        { zone_id: 'z2', ulx: 230, uly: 100, lrx: 400, lry: 300, system: 1 },
      ],
      measures: measureInfo,
    },
    ...globals,
  });
  const fileInput = $('import-input');
  return {
    $, body, systems, cards, orig, overlay, score, scoreNote, doc, storage, windowListeners,
    payload: () => JSON.parse($('export-text').value),
    saved: () => JSON.parse(storage.get(STATE_KEY) || "null"),
    key: (key, extra) => root.dispatch('keydown', { key, target: body, ...extra }),
    filter: async (value) => {
      $('filter-select').value = value;
      await $('filter-select').dispatch('change');
    },
    importJson: async (data) => {
      fileInput.value = 'fixture.json';
      fileInput.files = [{ text: async () => JSON.stringify(data) }];
      await fileInput.dispatch('change');
    },
  };
}

test('bulk pass only grades visible ungraded bars, with live filter counts and explicit system grades', async () => {
  const f = fixture();
  const [sys, other] = f.systems;
  await f.importJson({ grades: { m1: { grade: 'minor' }, m2: { grade: 'major' } } });
  await f.filter('flagged');
  assert.equal(other.item.classList.contains('is-hidden'), false);
  assert.equal(sys.bulk.disabled, false);
  assert.equal(sys.bulk.textContent, '✓ Pass 1 ungraded');
  assert.match(sys.bulk.title, /1 visible/);
  await sys.bulk.dispatch('click');
  const saved = f.saved();
  assert.equal(saved.grades.m1.grade, 'minor');
  assert.equal(saved.grades.m2.grade, 'major');
  assert.equal(saved.grades.m3.grade, 'pass');
  assert.equal(saved.grades.m4, undefined);
  assert.equal(saved.system_grades['1'], undefined);
  assert.equal(sys.bulk.textContent, '✓ 0 ungraded');
  assert.equal(sys.bulk.disabled, true);
  await sys.bulk.dispatch('click');
  assert.deepEqual(f.saved(), saved);
  await f.filter('issues');
  assert.equal(other.item.classList.contains('is-hidden'), true);
  assert.match(f.$('filter-count').textContent, /2\/5 bars/);
  await f.filter('events');
  assert.equal(f.$('filter-empty-state').classList.contains('is-hidden'), false);
  await f.$('show-all-btn').dispatch('click');
  assert.equal(f.$('filter-empty-state').classList.contains('is-hidden'), true);

  const measures = fixture({ scope: 'measures' });
  await measures.importJson({ system_grades: { '2': { grade: 'major' } }, grades: { m1: { grade: 'major' } } });
  await measures.filter('issues');
  assert.equal(measures.systems[1].item.classList.contains('is-hidden'), true);
  assert.equal(measures.$('filter-count').textContent, '1/5 bars');
  // Manually collapsing matching systems in Bars Only scope must NOT trigger filter-empty-state
  await measures.systems[0].item.querySelector('[data-action="toggle-sys-bars"]').dispatch('click');
  assert.equal(measures.$('filter-empty-state').classList.contains('is-hidden'), true);
});

test('saved XML reconciles applied edits, quarantines drift through reloads, and lets reviewers keep or discard drafts', async () => {
  const { hashMeiText, reconcileSavedState } = loadInternals().internals;
  const older = '<measure xml:id="m1" n="old"/>';
  const newer = '<measure xml:id="m1" n="new"/>';
  const origMei = { measures: { m1: newer }, systems: { '1': '<measure/>' } };
  const saved = {
    measure_mei_edits: { m1: older },
    system_mei_edits: { '1': origMei.systems['1'] },
    mei_edit_baselines: { measures: { m1: hashMeiText('<measure xml:id="m1"/>') } },
  };
  const reconciled = reconcileSavedState(saved, { origMei });
  assert.equal(reconciled.system_mei_edits['1'], undefined);
  assert.equal(reconciled.measure_mei_edits.m1, undefined);
  assert.equal(reconciled.stale_mei_edits.measures.m1, older);
  assert.equal(reconcileSavedState({ measure_mei_edits: { m1: older } }, { origMei }).mei_edit_baselines.measures.m1, hashMeiText(newer));
  // Prototype property IDs on plain origMei objects must not throw
  const protoRec = reconcileSavedState(
    { measure_mei_edits: { hasOwnProperty: '<measure xml:id="hasOwnProperty"/>' } },
    { origMei: { measures: {}, systems: {} } }
  );
  assert.equal(protoRec.measure_mei_edits.hasOwnProperty, '<measure xml:id="hasOwnProperty"/>');

  const open = (draft, originals = origMei) => fixture({
    storage: new Map([[STATE_KEY, JSON.stringify(draft)]]), originals,
  });
  const alreadyApplied = open(saved, { ...origMei, measures: { m1: older } });
  assert.deepEqual(alreadyApplied.payload().measure_mei_edits, {});
  assert.equal(alreadyApplied.$('stale-drafts-banner').classList.contains('is-hidden'), true);

  const f = open(saved);
  assert.equal(f.$('stale-drafts-banner').classList.contains('is-hidden'), false);
  assert.match(f.$('stale-drafts-banner').querySelector('[data-stale-drafts-text]').textContent, /1 bar\(s\) \(m1\)/);
  assert.deepEqual(f.payload().measure_mei_edits, {});
  f.cards.m1.note.value = 'Review note';
  await f.cards.m1.note.dispatch('input');
  const reloaded = open(f.saved());
  assert.equal(reloaded.$('stale-drafts-banner').classList.contains('is-hidden'), false);
  await reloaded.$('keep-stale-drafts-btn').dispatch('click');
  assert.equal(reloaded.payload().measure_mei_edits.m1, older);
  assert.equal(reloaded.saved().mei_edit_baselines.measures.m1, hashMeiText(newer));
  assert.equal(reloaded.payload().mei_edit_baselines, undefined);
  assert.equal(reloaded.$('stale-drafts-banner').classList.contains('is-hidden'), true);

  const discard = open(saved);
  await discard.$('discard-stale-drafts-btn').dispatch('click');
  assert.deepEqual(discard.saved().stale_mei_edits.measures, {});
  assert.deepEqual(discard.payload().measure_mei_edits, {});
  assert.equal(discard.$('stale-drafts-banner').classList.contains('is-hidden'), true);
});

async function zonePointer(f, type, x, y = 16, zid = 'z1') {
  const target = f.overlay.querySelector('g[data-zone-id="' + zid + '"]')?.querySelector('.facs-zone-rect') || f.overlay;
  await f.overlay.dispatch(type, { target, button: 0, pointerId: 1, clientX: x, clientY: y });
}

test('zone gestures use a client-pixel threshold, select first, layer handles above siblings, and undo only once', async () => {
  const f = fixture({ zones: 'edit' });
  assert.equal(f.$('zone-undo-btn').disabled, true);
  await zonePointer(f, 'pointerdown', 15);
  await zonePointer(f, 'pointermove', 18);
  await zonePointer(f, 'pointerup', 18);
  assert.match(f.$('zone-active-id').textContent, /z1/);
  assert.equal(f.saved(), null);
  const selected = f.overlay.children.at(-1);
  assert.equal(selected.dataset.zoneId, 'z1');
  assert.equal(Number(selected.querySelector('.facs-handle').getAttribute('width')), 120);
  assert.equal(Number(selected.querySelector('.facs-handle-hit').getAttribute('width')), 180);

  await zonePointer(f, 'pointerdown', 15);
  await zonePointer(f, 'pointermove', 18);
  await zonePointer(f, 'pointerup', 18);
  assert.equal(f.saved(), null);
  assert.equal(f.$('zone-undo-btn').disabled, true);

  await zonePointer(f, 'pointerdown', 15);
  await zonePointer(f, 'pointermove', 20);
  await zonePointer(f, 'pointermove', 21);
  await zonePointer(f, 'pointerup', 21);
  assert.equal(f.saved().zone_edits.z1.ulx, 160);
  assert.equal(f.$('zone-undo-btn').disabled, false);
  await f.$('zone-undo-btn').dispatch('click');
  assert.deepEqual(f.saved().zone_edits, {});
  assert.equal(f.$('zone-undo-btn').disabled, true);
});

test('import button opens the chooser, cancel preserves drafts and undo, confirmed import backs up and clears undo', async () => {
  const prompts = [];
  let proceed = false;
  const f = fixture({ zones: 'edit', confirm: (message) => { prompts.push(message); return proceed; } });
  await f.$('import-btn').dispatch('click');
  assert.equal(f.$('import-input').clicks, 1);
  await zonePointer(f, 'pointerdown', 15);
  await f.key('ArrowRight');
  await f.cards.m1.item.dispatch('click');
  await f.key('2');
  f.cards.m1.note.value = 'local review';
  await f.cards.m1.note.dispatch('input');
  const before = f.saved();
  const incoming = {
    grades: { m2: { grade: 'pass' }, m3: { grade: 'major', note: 'new' } },
    system_grades: { '2': { grade: '', note: 'system note' } },
    measure_mei_edits: { m2: '<measure xml:id="m2" label="draft"/>' },
    zone_edits: { z1: { action: 'delete' } },
    facs_links: { m1: '' },
  };
  await f.importJson(incoming);
  assert.match(prompts[0], /Bar grades: 1 → 2/);
  assert.match(prompts[0], /System notes: 0 → 1/);
  assert.match(prompts[0], /Bar MEI XML edits: 0 → 1/);
  assert.match(prompts[0], /Zone edits: 1 → 1\nFacsimile link edits: 0 → 1/);
  assert.deepEqual(f.saved(), before);
  assert.equal(f.cards.m1.note.value, 'local review');
  assert.equal(f.$('zone-undo-btn').disabled, false);
  assert.equal(f.storage.has(STATE_KEY + ':pre-import'), false);
  assert.equal(f.$('import-input').value, '');

  proceed = true;
  await f.$('zone-draw-btn').dispatch('click');
  await f.importJson(incoming);
  const backup = JSON.parse(f.storage.get(STATE_KEY + ':pre-import'));
  assert.ok(Number.isFinite(Date.parse(backup.saved_utc)));
  assert.deepEqual(backup.state, before);
  assert.equal(f.cards.m2.item.dataset.grade, 'pass');
  assert.equal(f.$('zone-undo-btn').disabled, true);
  assert.match(f.$('zone-active-id').textContent, /Select a box/);
  assert.equal(f.$('zone-draw-btn').classList.contains('draw-active'), false);
  await f.$('zone-undo-btn').dispatch('click');
  await f.key('z', { ctrlKey: true });
  assert.deepEqual(f.saved().zone_edits, incoming.zone_edits);
});

async function mixedLegacyExport(f, legacyFragment, nativeFragment) {
  await f.importJson({ meta: { workbench_version: 2 }, system_mei_edits: { '1': legacyFragment } });
  assert.deepEqual(f.payload().legacy_mei_edit_targets, { systems: ['1'], measures: [] });
  const [legacy, native] = f.systems;
  await legacy.edit.dispatch('click');
  legacy.editor.value = legacyFragment.replace('<measure ', '<measure label="v3 follow-up" ');
  await legacy.editor.dispatch('input');
  await native.edit.dispatch('click');
  native.editor.value = nativeFragment;
  await native.editor.dispatch('input');
  assert.deepEqual(f.payload().legacy_mei_edit_targets, { systems: ['1'], measures: [] });
  return f.payload();
}

test('v2 XML imports remain tagged after editing and v3 re-import, and clear their provenance on reset or exact revert', async () => {
  const f = fixture();
  const [legacy] = f.systems;
  const payload = await mixedLegacyExport(f, '<measure xml:id="m1"/>', '<measure xml:id="m5"/>');
  await f.importJson(payload);
  assert.deepEqual(f.payload().legacy_mei_edit_targets.systems, ['1']);
  await legacy.reset.dispatch('click');
  assert.equal(f.payload().legacy_mei_edit_targets, undefined);

  await f.importJson({ measure_mei_edits: { m1: '<measure xml:id="m1" label="legacy"/>' } });
  assert.deepEqual(f.payload().legacy_mei_edit_targets.measures, ['m1']);
  f.cards.m1.editor.value = f.orig.measures.m1;
  await f.cards.m1.editor.dispatch('input');
  assert.equal(f.payload().legacy_mei_edit_targets, undefined);
  assert.deepEqual(f.saved().mei_edit_baselines.measures, {});

  const { parseImportPayload } = loadInternals().internals;
  assert.throws(() => parseImportPayload({
    ...payload, legacy_mei_edit_targets: { systems: ['3'] },
  }), /must list imported XML edit IDs/);
});

test('local save failures warn on unload until a timestamped export covers the current edits', async () => {
  const f = fixture({ failSave: true });
  const unload = f.windowListeners.get('beforeunload');
  const event = { preventDefault() { this.prevented = true; } };
  unload(event);
  assert.equal(event.prevented, undefined);
  f.cards.m1.note.value = 'unsaved';
  await f.cards.m1.note.dispatch('input');
  assert.match(f.$('save-status').textContent, /Local save failed — Export JSON/);
  assert.equal(f.$('save-status').classList.contains('major'), true);
  unload(event);
  assert.equal(event.prevented, true);
  assert.equal(event.returnValue, '');
  await f.$('export-btn').dispatch('click');
  assert.match(f.doc.downloaded, /^fixture_review_v3_\d{8}_\d{6}\.json$/);
  assert.match(f.$('cli-handoff-cmd').value, new RegExp(f.doc.downloaded.replace('.', '\\.')));
  assert.match(f.$('cli-handoff-cmd').value, /--work-page 2/);
  assert.match(f.$('cli-handoff-cmd').value, /--dry-run --zone-overrides/);
  assert.match(f.$('cli-handoff-cmd').value, /--in-place --zone-overrides/);
  event.prevented = false;
  unload(event);
  assert.equal(event.prevented, false);
});

test('XML expansion, linked stale panes, missing SVG IDs, and viewport-safe caret jumps', async () => {
  const f = fixture();
  const [sys] = f.systems;
  const bar = f.cards.m1;
  await bar.edit.dispatch('click');
  await bar.expand.dispatch('click');
  assert.equal(bar.view.classList.contains('expanded'), true);
  assert.equal(bar.editor.classList.contains('expanded'), true);
  await bar.expand.dispatch('click');
  assert.equal(bar.editor.classList.contains('expanded'), false);
  bar.editor.value = '<measure xml:id="m1"><note xml:id  =  \'n.1\'/></measure>';
  await bar.editor.dispatch('input');
  assert.equal(bar.badge.classList.contains('is-hidden'), false);
  assert.equal(sys.pane.classList.contains('is-stale'), true);
  assert.equal(f.cards.m2.pane.classList.contains('is-stale'), false);

  bar.editor.focusCalls = [];
  bar.editor.getBoundingClientRect = () => ({ top: 650, bottom: 950 });
  await f.score.dispatch('click', { target: f.scoreNote });
  assert.equal(bar.editor.focusCalls.length, 0);
  assert.equal(bar.editor.value.slice(...bar.editor.selection), "xml:id  =  'n.1'");
  bar.editor.getBoundingClientRect = () => ({ top: 100, bottom: 300 });
  await f.score.dispatch('click', { target: f.scoreNote });
  assert.equal(bar.editor.focusCalls.at(-1).preventScroll, true);

  // Live missing-ID check inspects edited XML text even when stale <pre> DOM still contains the old .x-el
  sys.view.append(new MockElement('span', { classes: ['x-el'], dataset: { meiId: 'n.1' } }));
  await sys.edit.dispatch('click');
  assert.match(sys.status.textContent, /overlaps bar edit/);
  sys.editor.value = '<measure xml:id="m1"/>';
  await sys.editor.dispatch('input');
  assert.equal(f.cards.m2.pane.classList.contains('is-stale'), true);
  await f.score.dispatch('click', { target: f.scoreNote });
  assert.match(f.$('sync-status').textContent, /#n\.1 not found in edited XML — SVG is pre-edit/);
  // Re-adding the ID clears the missing-ID notice path
  sys.editor.value = '<measure xml:id="m1"><note xml:id="n.1"/></measure>';
  await sys.editor.dispatch('input');
  await f.score.dispatch('click', { target: f.scoreNote });
  assert.doesNotMatch(f.$('sync-status').textContent, /not found in edited XML/);
});

test('keyboard navigation grades active bars or systems, focuses notes, and edits zones only outside controls', async () => {
  const f = fixture({ zones: 'edit' });
  await f.key('j');
  assert.equal(f.cards.m1.item.classList.contains('is-kb-active'), true);
  assert.equal(f.cards.m1.item.scrolled.block, 'nearest');
  await f.key('1');
  assert.equal(f.cards.m1.item.dataset.grade, 'pass');
  await f.key('J');
  await f.key('2');
  assert.equal(f.cards.m2.item.dataset.grade, 'minor');
  await f.key('k');
  await f.key('3');
  assert.equal(f.cards.m1.item.dataset.grade, 'major');
  await f.key('0');
  await f.key('u');
  assert.equal(f.cards.m3.item.classList.contains('is-kb-active'), true);
  await f.cards.m5.item.dispatch('click');
  await f.key('1');
  await f.key('u');
  assert.equal(f.cards.m1.item.classList.contains('is-kb-active'), true);
  let prevented = false;
  await f.key('n', { preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(f.cards.m1.note.focusCalls.length, 1);
  await f.key('3', { target: { isContentEditable: true } });
  assert.equal(f.cards.m1.item.dataset.grade, '');

  await f.key('s');
  await f.systems[1].item.dispatch('click');
  await f.key('3');
  assert.equal(f.systems[1].item.dataset.sysGrade, 'major');
  await f.key('n');
  assert.equal(f.systems[1].note.focusCalls.length, 1);
  assert.match(f.$('stat-sys').textContent, /1\/2 \(0 Min, 1 Maj\)/);

  await f.importJson({ grades: { m1: { grade: 'major' } }, system_grades: { '1': { grade: 'pass' } } });
  assert.equal(f.systems[0].conflict.classList.contains('is-hidden'), false);
  await zonePointer(f, 'pointerdown', 15);
  await f.key('ArrowRight', { shiftKey: true, target: f.$('zone-ulx') });
  assert.deepEqual(f.saved().zone_edits, {});
  await f.key('ArrowRight', { shiftKey: true });
  await f.key('ArrowDown');
  assert.equal(f.saved().zone_edits.z1.ulx, 110);
  assert.equal(f.saved().zone_edits.z1.uly, 101);
  await f.key('z', { ctrlKey: true });
  assert.equal(f.saved().zone_edits.z1.uly, 100);
  await f.key('Delete');
  assert.equal(f.saved().zone_edits.z1.action, 'delete');
  await f.key('z', { metaKey: true });
  assert.equal(f.saved().zone_edits.z1.ulx, 110);
});

test('draw and relink offers to delete the displaced box and undoes both changes together', async () => {
  const prompts = [];
  const f = fixture({ zones: 'edit', confirm: (message) => { prompts.push(message); return true; } });
  assert.match(f.$('zone-integrity-badge').textContent, /Unlinked: 3 · Unused: 0/);
  await f.$('zone-draw-btn').dispatch('click');
  await zonePointer(f, 'pointerdown', 55, 55);
  await zonePointer(f, 'pointermove', 75, 75);
  await zonePointer(f, 'pointerup', 75, 75);
  const newZone = Object.keys(f.saved().zone_edits)[0];
  assert.match(f.$('zone-integrity-badge').textContent, /Unused: 1/);
  const select = f.$('zone-measure-select');
  select.value = 'm1';
  await select.dispatch('change');
  assert.match(prompts[0], /displaced unused zone z1/);
  assert.equal(f.saved().zone_edits.z1.action, 'delete');
  assert.equal(f.saved().facs_links.m1, newZone);
  assert.match(f.$('zone-integrity-badge').textContent, /Unused: 0/);
  await f.$('zone-undo-btn').dispatch('click');
  assert.equal(f.saved().zone_edits.z1, undefined);
  assert.deepEqual(f.saved().facs_links, {});
  assert.equal(f.saved().zone_edits[newZone].action, 'add');
});

test('sticky offsets track initial, audio and inspector heights without ResizeObserver', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const header = body.append(new MockElement('header', { classes: ['topbar'] }));
  const settings = body.append(new MockElement('nav', { id: 'settings-bar' }));
  const toggle = header.append(new MockElement('button', { id: 'toggle-audio-btn' }));
  const audio = header.append(new MockElement('div', { id: 'audio-row' }));
  const inspector = header.append(new MockElement('div', { id: 'inspector-row' }));
  const toolbar = inspector.append(new MockElement('div', { id: 'zone-toolbar' }));
  Object.defineProperty(header, 'offsetHeight', {
    get() {
      return 40 + (audio.classList.contains('is-hidden') ? 0 : 32)
        + (inspector.classList.contains('is-hidden') ? 0 : 20)
        + (toolbar.classList.contains('is-hidden') ? 0 : 24);
    },
  });
  for (const el of [root, settings]) {
    el.style = { setProperty(name, value) { this[name] = value; } };
  }
  loadInternals({
    document: {
      body, documentElement: root,
      getElementById: (id) => root.querySelector('#' + id),
      querySelector: (sel) => root.querySelector(sel),
      querySelectorAll: (sel) => root.querySelectorAll(sel),
      addEventListener: (type, cb) => root.addEventListener(type, cb),
    },
    __REVIEW_META__: { defaults: { zones: 'view' } },
    __REVIEW_ORIG_MEI__: {},
    __REVIEW_AUDIO_DATA__: { has_audio: true, notes: [['n1', 'm1', 1, 0, 100, 60]] },
  });
  function expectHeight(px) {
    assert.equal(root.style['--topbar-height'], px);
    assert.equal(settings.style['--topbar-height'], px);
  }
  expectHeight('72px');
  await toggle.click();
  expectHeight('40px');
  await root.dispatch('keydown', { key: 'z', target: body });
  expectHeight('84px');
  await toggle.click();
  expectHeight('116px');
  await root.dispatch('keydown', { key: 'z', target: body });
  expectHeight('72px');
});

test('view preferences never restore Edit Boxes and store scope by template default', async () => {
  const storage = new Map([[PREFS_KEY, JSON.stringify({ zones: 'edit', scope: 'measures' })]]);
  const keyboard = fixture({ storage });
  assert.equal(keyboard.body.dataset.zones, 'view');
  assert.equal(keyboard.body.dataset.scope, 'both');
  assert.equal(keyboard.$('inspector-row').classList.contains('is-hidden'), true);
  await keyboard.key('z');
  assert.equal(keyboard.body.dataset.zones, 'edit');
  assert.equal(keyboard.$('inspector-row').classList.contains('is-hidden'), false);
  assert.notEqual(JSON.parse(storage.get(PREFS_KEY)).zones, 'edit');
  await keyboard.key('s');
  await keyboard.key('s');
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).scope_by_default.both, 'measures');
  const canon = fixture({ storage, scope: 'system' });
  assert.equal(canon.body.dataset.scope, 'system');
  assert.equal(canon.body.dataset.zones, 'view');
  assert.equal(fixture({ storage, zones: 'edit' }).body.dataset.zones, 'edit');
  assert.equal(fixture({ storage }).body.dataset.scope, 'measures');
});

test('offline audio playback helpers chain ties in system view, sound tied-in notes in bar view, and respect muted staves', () => {
  const {
    clampAudioSpeed,
    sanitizeAudioPrefs,
    midiPitchToHz,
    parseAudioData,
    buildPlaybackPlan,
    activePlaybackAtTime,
  } = loadInternals().internals;

  assert.equal(clampAudioSpeed(0.1), 0.25);
  assert.equal(clampAudioSpeed(4.5), 3);
  assert.equal(clampAudioSpeed(123 / 120), 1.025);
  assert.equal(clampAudioSpeed('bad'), 1);

  assert.deepEqual({ ...sanitizeAudioPrefs({ speed: 1.5, timbre: 'harpsichord', loop: true }) }, {
    speed: 1.5, timbre: 'harpsichord', loop: true,
  });
  assert.deepEqual({ ...sanitizeAudioPrefs({ speed: 1.37, timbre: 'piano', loop: false }) }, {
    speed: 1.37, timbre: 'piano', loop: false,
  });
  assert.deepEqual({ ...sanitizeAudioPrefs({ speed: 9, timbre: 'kazoo', loop: 0 }) }, {
    speed: 1, timbre: 'organ', loop: false,
  });
  assert.deepEqual({ ...sanitizeAudioPrefs({ speed: 0.1 }, 'harpsichord') }, {
    speed: 1, timbre: 'harpsichord', loop: false,
  });
  assert.equal(Math.round(midiPitchToHz(69)), 440);
  assert.ok(Math.abs(midiPitchToHz(60) - 261.6256) < 0.01);

  const audio = parseAudioData({
    has_audio: true,
    base_bpm: 96,
    has_tempo_changes: true,
    default_timbre: 'harpsichord',
    encoded_instrument_label: 'Harpsichord (GM 6)',
    staves: [{ n: 1, label: 'S1 (G2)' }, { n: 2, label: 'S2 (F4)' }],
    measures: { m1: [1000, 3000], m2: [3000, 5000] },
    systems: { '1': [1000, 5000] },
    notes: [
      // Opening rest 1000..1500, then 3-note tie chain n1 -> n2 -> n3 across m1/m2 on staff 1
      ['n1', 'm1', 1, 1500, 1500, 60],
      ['n2', 'm2', 1, 3000, 1000, 60, 'n1'],
      ['n3', 'm2', 1, 4000, 1000, 60, 'n2'],
      // Staff 2 note in m1 + open circular-repeat note (no tiePrev) in m2
      ['b1', 'm1', 2, 1000, 2000, 48],
      ['b2', 'm2', 2, 3000, 2000, 55],
    ],
  });
  assert.equal(audio.hasAudio, true);
  assert.equal(audio.baseBpm, 96);
  assert.equal(audio.hasTempoChanges, true);
  assert.equal(audio.defaultTimbre, 'harpsichord');
  assert.equal(audio.encodedInstrumentLabel, 'Harpsichord (GM 6)');

  // Full system playback: n1->n2->n3 merges into 1 sustained audio event, while all 3 noteheads stay visually separate
  const sysPlan = buildPlaybackPlan(audio, { kind: 'system', targetId: '1', measureIds: ['m1', 'm2'] });
  assert.equal(sysPlan.durationMs, 4000);
  assert.equal(sysPlan.visualEvents.length, 5);
  assert.equal(sysPlan.audioEvents.length, 3);
  const tiedChain = sysPlan.audioEvents.find((e) => e.id === 'n1');
  assert.equal(tiedChain.startMs, 500);
  assert.equal(tiedChain.endMs, 4000);

  // Visual tracking during opening rest (relMs=200: b1 sounds on S2, m1 active) and across tie boundary
  const at200 = activePlaybackAtTime(sysPlan, 200);
  assert.equal(at200.measureId, 'm1');
  assert.deepEqual([...at200.noteIds], ['b1']);
  const at2500 = activePlaybackAtTime(sysPlan, 2500);
  assert.equal(at2500.measureId, 'm2');
  assert.deepEqual([...at2500.noteIds].sort(), ['b2', 'n2']);
  const at3500 = activePlaybackAtTime(sysPlan, 3500);
  assert.deepEqual([...at3500.noteIds].sort(), ['b2', 'n3']);

  // Single-bar playback of m2: n2's predecessor n1 is outside m2, so n2 DOES sound and sustains into n3!
  const m2Plan = buildPlaybackPlan(audio, { kind: 'measure', targetId: 'm2' });
  assert.equal(m2Plan.durationMs, 2000);
  assert.equal(m2Plan.audioEvents.length, 2);
  const m2Tie = m2Plan.audioEvents.find((e) => e.id === 'n2');
  assert.equal(m2Tie.startMs, 0);
  assert.equal(m2Tie.endMs, 2000);

  // Muting staff 2 removes staff 2 from both audio and visual events
  const mutedPlan = buildPlaybackPlan(audio, { kind: 'system', targetId: '1', measureIds: ['m1', 'm2'], mutedStaves: new Set([2]) });
  assert.equal(mutedPlan.audioEvents.length, 1);
  assert.equal(mutedPlan.visualEvents.every((e) => e.staff === 1), true);
  assert.equal(activePlaybackAtTime(mutedPlan, 200).measureId, 'm1'); // rest-only start still identifies m1!

  // Short trailing 128th note preserves exact measure timemap window without stretching durationMs
  const shortAudio = parseAudioData({
    has_audio: true,
    staves: [{ n: 1, label: 'S1' }],
    measures: { m_short: [0, 500] },
    systems: { '1': [0, 500] },
    notes: [['n_128', 'm_short', 1, 484, 16, 72]],
  });
  const shortPlan = buildPlaybackPlan(shortAudio, { kind: 'measure', targetId: 'm_short' });
  assert.equal(shortPlan.durationMs, 500);
  assert.equal(shortPlan.visualEvents[0].startMs, 484);
  assert.equal(shortPlan.visualEvents[0].endMs, 500);
  assert.equal(shortPlan.audioEvents[0].endMs, 500);
});

test('offline audio DOM player handles play/stop, speed, timbre, staff mute, stale XML badge, Space/Esc, and loop', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const $ = (id) => root.querySelector('#' + id);
  const storage = new Map();
  for (const id of [
    'stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-zones', 'stat-acc',
    'save-status', 'sync-status', 'zone-active-id', 'zone-integrity-badge', 'filter-count', 'copy-status',
  ]) {
    body.append(new MockElement('span', { id }));
  }
  body.append(new MockElement('div', { id: 'inspector-row', classes: ['is-hidden'] }));
  body.append(new MockElement('div', { id: 'zone-toolbar', classes: ['is-hidden'] }));
  body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  body.append(new MockElement('textarea', { id: 'export-text' }));
  body.append(new MockElement('textarea', { id: 'cli-handoff-cmd' }));
  const toggleAudioBtn = body.append(new MockElement('button', { id: 'toggle-audio-btn', textContent: '♪ 100% · ♩120' }));
  const audioRow = body.append(new MockElement('div', { id: 'audio-row' }));
  const stopBtn = audioRow.append(new MockElement('button', { id: 'audio-stop-btn' }));
  const audioStatus = audioRow.append(new MockElement('span', { id: 'audio-status' }));
  const audioStale = audioRow.append(new MockElement('span', { id: 'audio-stale-badge', classes: ['is-hidden'] }));
  const tempoSlider = audioRow.append(new MockElement('input', { id: 'audio-tempo-slider', value: '100' }));
  const tempoPct = audioRow.append(new MockElement('input', { id: 'audio-tempo-pct', value: '100' }));
  const tempoBpm = audioRow.append(new MockElement('input', { id: 'audio-tempo-bpm', value: '120' }));
  const speedSeg = audioRow.append(new MockElement('div', { id: 'audio-speed-seg' }));
  const speedBtns = {};
  for (const sp of ['0.5', '1', '2', '3']) {
    speedBtns[sp] = speedSeg.append(new MockElement('button', { dataset: { audioSpeed: sp } }));
  }
  const timbreSeg = audioRow.append(new MockElement('div', { id: 'audio-timbre-seg' }));
  const organBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'organ' } }));
  const harpBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'harpsichord' } }));
  const pianoBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'piano' } }));
  const loopCb = audioRow.append(new MockElement('input', { id: 'audio-loop-toggle' }));
  loopCb.checked = false;
  const stavesWrap = audioRow.append(new MockElement('div', { id: 'audio-staves-wrap' }));

  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
  }));
  const playSysBtn = sec1.append(new MockElement('button', { classes: ['play-btn'], dataset: { action: 'play-system', system: '1' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));

  const svg = sec1.append(new MockElement('svg', { classes: ['verovio-svg'], dataset: { vrvKind: 'system', system: '1' } }));
  const measG = svg.append(new MockElement('g', { classes: ['measure'], dataset: { meiId: 'm1' } }));
  const note1 = measG.append(new MockElement('g', { classes: ['note'], dataset: { meiId: 'n1' } }));
  const note2 = measG.append(new MockElement('g', { classes: ['note'], dataset: { meiId: 'n2' } }));

  const card1 = sec1.append(new MockElement('article', {
    classes: ['bar-card'],
    dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
  }));
  const playM1Btn = card1.append(new MockElement('button', { classes: ['play-btn'], dataset: { action: 'play-measure', measureId: 'm1' } }));
  card1.append(new MockElement('textarea', { classes: ['bar-note'] }));

  const scheduledOscs = [];
  let fakeNow = 10.0;
  let rafCallback = null;
  let intervalCallback = null;

  class FakeAudioParam {
    constructor() { this.value = 0; this.events = []; }
    setValueAtTime(v, t) { this.value = v; this.events.push(['set', v, t]); }
    linearRampToValueAtTime(v, t) { this.events.push(['lin', v, t]); }
    exponentialRampToValueAtTime(v, t) { this.events.push(['exp', v, t]); }
    cancelScheduledValues(t) { this.events.push(['cancel', t]); }
  }
  class FakeAudioContext {
    constructor() { this.state = 'running'; this.destination = {}; }
    get currentTime() { return fakeNow; }
    async resume() { this.state = 'running'; }
    createGain() { return { gain: new FakeAudioParam(), connect() {}, disconnect() {} }; }
    createOscillator() {
      const osc = {
        type: 'sine',
        frequency: new FakeAudioParam(),
        startedAt: null,
        stoppedAt: null,
        setPeriodicWave(w) { this.usedWave = w; },
        connect() {},
        disconnect() {},
        start(t) { this.startedAt = t; },
        stop(t) { this.stoppedAt = t; },
      };
      scheduledOscs.push(osc);
      return osc;
    }
    createPeriodicWave(real, imag) { return { wave: imag[2] > 0.5 ? 'organ' : 'piano' }; }
    createBiquadFilter() { return { type: 'lowpass', frequency: new FakeAudioParam(), connect() {}, disconnect() {} }; }
    createStereoPanner() { return { pan: new FakeAudioParam(), connect() {}, disconnect() {} }; }
  }

  const doc = {
    body,
    getElementById: $,
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    createElement: (tag) => new MockElement(tag),
    createTextNode: (txt) => new MockElement('#text', { textContent: txt }),
    addEventListener: (type, cb) => root.addEventListener(type, cb),
  };

  loadInternals({
    document: doc,
    AudioContext: FakeAudioContext,
    requestAnimationFrame: (cb) => { rafCallback = cb; return 1; },
    cancelAnimationFrame: () => { rafCallback = null; },
    setInterval: (cb) => { intervalCallback = cb; return 1; },
    clearInterval: () => { intervalCallback = null; },
    localStorage: {
      getItem: (k) => storage.get(k) || null,
      setItem: (k, v) => storage.set(k, v),
    },
    __REVIEW_META__: {
      review_id: 'audio_dom_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      has_audio: true,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'view' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1"/>' },
      measures: { m1: '<measure xml:id="m1" n="1"/>' },
    },
    __REVIEW_FACS_DATA__: {
      surface_id: 's1', has_facsimile: false, width: 100, height: 100,
      zones: [], measures: [{ measure_id: 'm1', measure_n: '1', system: 1, facs_zone_id: '' }],
    },
    __REVIEW_AUDIO_DATA__: {
      has_audio: true,
      staves: [{ n: 1, label: 'S1 (G2)' }, { n: 2, label: 'S2 (F4)' }],
      measures: { m1: [0, 1000] },
      systems: { '1': [0, 1000] },
      notes: [
        ['n1', 'm1', 1, 0, 500, 69],
        ['n2', 'm1', 2, 500, 500, 57],
      ],
    },
  });

  // Staff mute checkboxes populated from AUDIO_DATA.staves; audio bar is visible by default
  const staffCbs = stavesWrap.querySelectorAll('input');
  assert.equal(staffCbs.length, 2);
  assert.equal(audioRow.classList.contains('is-hidden'), false);
  assert.equal(toggleAudioBtn.textContent, '♪ 100% · ♩120');
  assert.equal(tempoSlider.value, '100');
  assert.equal(tempoPct.value, '100');
  assert.equal(tempoBpm.value, '120');

  // Toggle audio bar closed and open again (persists audio_bar_open)
  await toggleAudioBtn.dispatch('click');
  assert.equal(audioRow.classList.contains('is-hidden'), true);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_bar_open, false);
  await toggleAudioBtn.dispatch('click');
  assert.equal(audioRow.classList.contains('is-hidden'), false);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_bar_open, true);

  // Start playing measure m1
  await playM1Btn.dispatch('click', { stopPropagation() {} });
  assert.equal(audioRow.classList.contains('is-hidden'), false);
  assert.equal(playM1Btn.classList.contains('is-playing'), true);
  assert.equal(stopBtn.disabled, false);
  assert.match(audioStatus.textContent, /Playing m\. 1/);
  assert.equal(note1.classList.contains('vrv-playing'), true);
  assert.equal(note2.classList.contains('vrv-playing'), false);
  assert.equal(measG.classList.contains('vrv-measure-playing'), true);
  assert.equal(card1.classList.contains('is-playing-card'), true);
  assert.equal(scheduledOscs.length, 1);
  assert.equal(scheduledOscs[0].usedWave?.wave, 'organ');
  assert.equal(Math.round(scheduledOscs[0].frequency.value), 440);

  // Advance clock into second note (0.6s after anchor at 10.04s -> 600ms -> n2 lights up)
  fakeNow = 10.64;
  intervalCallback?.();
  rafCallback?.();
  assert.equal(note1.classList.contains('vrv-playing'), false);
  assert.equal(note2.classList.contains('vrv-playing'), true);
  assert.equal(scheduledOscs.length, 2);

  // Switch speed to 2x (does NOT clobber unset audio_timbre), then continuous slider/BPM & timbre to harpsichord/piano
  await speedBtns['2'].dispatch('click');
  assert.equal(toggleAudioBtn.textContent, '▶ 200% · ♩240');
  assert.equal(tempoSlider.value, '200');
  assert.equal(tempoPct.value, '200');
  assert.equal(tempoBpm.value, '240');
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_speed, 2);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_timbre, undefined);

  // Continuous tempo slider (135% -> non-preset value, BPM = 162) & exact 1-BPM input (123 BPM)
  tempoSlider.value = '135';
  await tempoSlider.dispatch('input');
  assert.equal(tempoPct.value, '135');
  assert.equal(tempoBpm.value, '162');
  assert.equal(speedBtns['1'].classList.contains('active'), false);
  assert.equal(speedBtns['2'].classList.contains('active'), false);
  await tempoSlider.dispatch('change');
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_speed, 1.35);

  tempoBpm.value = '123';
  await tempoBpm.dispatch('change');
  assert.equal(tempoBpm.value, '123');
  assert.equal(tempoPct.value, '103');
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_speed, 1.025);

  // Out-of-range / blank percent inputs clamp or restore cleanly
  tempoPct.value = '999';
  await tempoPct.dispatch('change');
  assert.equal(tempoPct.value, '300');
  assert.equal(speedBtns['3'].classList.contains('active'), true);
  tempoPct.value = '';
  await tempoPct.dispatch('change');
  assert.equal(tempoPct.value, '300');

  // Keyboard shortcuts [, ], \ adjust and reset tempo
  await root.dispatch('keydown', { key: '\\', target: body, preventDefault() {} });
  assert.equal(tempoPct.value, '100');
  await root.dispatch('keydown', { key: ']', target: body, preventDefault() {} });
  assert.equal(tempoPct.value, '110');
  await root.dispatch('keydown', { key: '[', target: body, preventDefault() {} });
  assert.equal(tempoPct.value, '100');

  await harpBtn.dispatch('click');
  assert.equal(harpBtn.classList.contains('active'), true);
  assert.equal(organBtn.classList.contains('active'), false);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_timbre, 'harpsichord');
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_timbre_explicit, true);

  await pianoBtn.dispatch('click');
  assert.equal(pianoBtn.classList.contains('active'), true);
  assert.equal(harpBtn.classList.contains('active'), false);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_timbre, 'piano');
  assert.equal(scheduledOscs.at(-1)?.usedWave?.wave, 'piano');

  // Enable loop and advance past duration -> stays playing and resets highlight to beat 1
  loopCb.checked = true;
  await loopCb.dispatch('change');
  fakeNow += 2.0;
  rafCallback?.();
  assert.equal(playM1Btn.classList.contains('is-playing'), true);
  assert.equal(note1.classList.contains('vrv-playing'), true);

  // Mute Staff 1 mid-playback -> re-anchors and unhighlights Staff 1 note n1
  staffCbs[0].checked = false;
  await staffCbs[0].dispatch('change');
  assert.equal(note1.classList.contains('vrv-playing'), false);
  staffCbs[0].checked = true;
  await staffCbs[0].dispatch('change');

  // Escape stops playback cleanly and clears all playing classes
  await root.dispatch('keydown', { key: 'Escape', target: body });
  assert.equal(playM1Btn.classList.contains('is-playing'), false);
  assert.equal(note1.classList.contains('vrv-playing'), false);
  assert.equal(measG.classList.contains('vrv-measure-playing'), false);
  assert.equal(card1.classList.contains('is-playing-card'), false);

  // Space starts playback on active item (m1) and stops it on second Space
  let spacePrevented = false;
  await root.dispatch('keydown', { key: ' ', target: body, preventDefault() { spacePrevented = true; } });
  assert.equal(spacePrevented, true);
  assert.equal(playM1Btn.classList.contains('is-playing'), true);
  await root.dispatch('keydown', { key: ' ', target: body, preventDefault() {} });
  assert.equal(playM1Btn.classList.contains('is-playing'), false);

  // Play Sys button also works & toggling off when finished (non-loop) clears cleanly
  loopCb.checked = false;
  await loopCb.dispatch('change');
  await playSysBtn.dispatch('click', { stopPropagation() {} });
  assert.equal(playSysBtn.classList.contains('is-playing'), true);
  assert.equal(audioStale.classList.contains('is-hidden'), true);
  fakeNow += 5.0;
  intervalCallback?.();
  assert.equal(playSysBtn.classList.contains('is-playing'), false);
  assert.equal(stopBtn.disabled, true);
});

test('offline audio honors MEI default_timbre, custom base_bpm scaling, and persisted audio_bar_open state', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const $ = (id) => root.querySelector('#' + id);
  const PREFS_KEY = 'ddt-01-review-v2-prefs';
  // Legacy v3 prefs always stored bare audio_timbre:'organ'; it must NOT override MEI default_timbre:'harpsichord'
  const storage = new Map([
    [PREFS_KEY, JSON.stringify({ audio_speed: 1.5, audio_timbre: 'organ', audio_bar_open: false })],
  ]);
  for (const id of [
    'stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-zones', 'stat-acc',
    'save-status', 'sync-status', 'zone-active-id', 'zone-integrity-badge', 'filter-count', 'copy-status',
  ]) {
    body.append(new MockElement('span', { id }));
  }
  body.append(new MockElement('div', { id: 'inspector-row', classes: ['is-hidden'] }));
  body.append(new MockElement('div', { id: 'zone-toolbar', classes: ['is-hidden'] }));
  body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  body.append(new MockElement('textarea', { id: 'export-text' }));
  body.append(new MockElement('textarea', { id: 'cli-handoff-cmd' }));
  const toggleAudioBtn = body.append(new MockElement('button', { id: 'toggle-audio-btn' }));
  const audioRow = body.append(new MockElement('div', { id: 'audio-row' }));
  const stopBtn = audioRow.append(new MockElement('button', { id: 'audio-stop-btn' }));
  audioRow.append(new MockElement('span', { id: 'audio-status' }));
  audioRow.append(new MockElement('span', { id: 'audio-stale-badge', classes: ['is-hidden'] }));
  const tempoSlider = audioRow.append(new MockElement('input', { id: 'audio-tempo-slider', value: '100' }));
  const tempoPct = audioRow.append(new MockElement('input', { id: 'audio-tempo-pct', value: '100' }));
  const tempoBpm = audioRow.append(new MockElement('input', { id: 'audio-tempo-bpm', value: '84' }));
  audioRow.append(new MockElement('div', { id: 'audio-speed-seg' }));
  const timbreSeg = audioRow.append(new MockElement('div', { id: 'audio-timbre-seg' }));
  const organBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'organ' } }));
  const harpBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'harpsichord' } }));
  const pianoBtn = timbreSeg.append(new MockElement('button', { dataset: { audioTimbre: 'piano' } }));
  audioRow.append(new MockElement('input', { id: 'audio-loop-toggle' }));
  audioRow.append(new MockElement('div', { id: 'audio-staves-wrap' }));
  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
  }));
  sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));
  const card1 = sec1.append(new MockElement('article', {
    classes: ['bar-card'],
    dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
  }));
  const playM1Btn = card1.append(new MockElement('button', { classes: ['play-btn'], dataset: { action: 'play-measure', measureId: 'm1' } }));
  card1.append(new MockElement('textarea', { classes: ['bar-note'] }));

  class MiniAudioParam {
    constructor() { this.value = 0; }
    setValueAtTime(v) { this.value = v; }
    linearRampToValueAtTime() {}
    exponentialRampToValueAtTime() {}
    cancelScheduledValues() {}
  }
  class MiniAudioContext {
    constructor() { this.state = 'running'; this.destination = {}; }
    get currentTime() { return 1.0; }
    async resume() { this.state = 'running'; }
    createGain() { return { gain: new MiniAudioParam(), connect() {}, disconnect() {} }; }
    createOscillator() { return { frequency: new MiniAudioParam(), start() {}, stop() {}, connect() {}, disconnect() {} }; }
  }

  const doc = {
    body,
    getElementById: $,
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    createElement: (tag) => new MockElement(tag),
    createTextNode: (txt) => new MockElement('#text', { textContent: txt }),
    addEventListener: (type, cb) => root.addEventListener(type, cb),
  };

  loadInternals({
    document: doc,
    AudioContext: MiniAudioContext,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    localStorage: { getItem: (k) => storage.get(k) || null, setItem: (k, v) => storage.set(k, v) },
    __REVIEW_META__: {
      review_id: 'audio_mei_default_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      has_audio: true,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'view' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1"/>' },
      measures: { m1: '<measure xml:id="m1" n="1"/>' },
    },
    __REVIEW_FACS_DATA__: {
      surface_id: 's1', has_facsimile: false, width: 100, height: 100,
      zones: [], measures: [{ measure_id: 'm1', measure_n: '1', system: 1, facs_zone_id: '' }],
    },
    __REVIEW_AUDIO_DATA__: {
      has_audio: true,
      base_bpm: 84,
      default_timbre: 'harpsichord',
      encoded_instrument_label: 'Harpsichord (GM 6)',
      staves: [{ n: 1, label: 'S1' }],
      measures: { m1: [0, 1000] },
      systems: { '1': [0, 1000] },
      notes: [['n1', 'm1', 1, 0, 500, 69]],
    },
  });

  // 1. Saved audio_bar_open:false starts collapsed; bare legacy audio_timbre:'organ' yields to MEI 'harpsichord'; 1.5x * 84 = 126 BPM
  assert.equal(audioRow.classList.contains('is-hidden'), true);
  assert.equal(toggleAudioBtn.textContent, '♪ 150% · ♩126');
  assert.equal(tempoSlider.value, '150');
  assert.equal(tempoPct.value, '150');
  assert.equal(tempoBpm.value, '126');
  assert.equal(tempoBpm.min, '21');
  assert.equal(tempoBpm.max, '252');
  assert.equal(harpBtn.classList.contains('active'), true);
  assert.equal(organBtn.classList.contains('active'), false);
  assert.equal(pianoBtn.classList.contains('active'), false);

  // 2. Starting playback while barOpen:false auto-reveals audioRow (Stop/status visible), and Stop collapses it back!
  await playM1Btn.dispatch('click', { stopPropagation() {} });
  assert.equal(audioRow.classList.contains('is-hidden'), false);
  assert.equal(toggleAudioBtn.textContent, '▶ 150% · ♩126');
  // Clicking toggle button during playback can dismiss the bar cleanly and re-open it
  await toggleAudioBtn.dispatch('click');
  assert.equal(audioRow.classList.contains('is-hidden'), true);
  await toggleAudioBtn.dispatch('click');
  assert.equal(audioRow.classList.contains('is-hidden'), false);
  // Collapse again, then stop -> stays collapsed
  await toggleAudioBtn.dispatch('click');
  await stopBtn.dispatch('click');
  assert.equal(audioRow.classList.contains('is-hidden'), true);
  assert.equal(JSON.parse(storage.get(PREFS_KEY)).audio_bar_open, false);

  // 3. Explicit audio_timbre_explicit:true ('organ') DOES override MEI 'harpsichord' on reload
  const storageExplicit = new Map([
    [PREFS_KEY, JSON.stringify({ audio_timbre: 'organ', audio_timbre_explicit: true })],
  ]);
  loadInternals({
    document: doc,
    localStorage: { getItem: (k) => storageExplicit.get(k) || null, setItem: (k, v) => storageExplicit.set(k, v) },
    __REVIEW_META__: {
      review_id: 'audio_explicit_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      has_audio: true,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'view' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1"/>' },
      measures: { m1: '<measure xml:id="m1" n="1"/>' },
    },
    __REVIEW_FACS_DATA__: {
      surface_id: 's1', has_facsimile: false, width: 100, height: 100,
      zones: [], measures: [{ measure_id: 'm1', measure_n: '1', system: 1, facs_zone_id: '' }],
    },
    __REVIEW_AUDIO_DATA__: {
      has_audio: true,
      base_bpm: 84,
      default_timbre: 'harpsichord',
      staves: [{ n: 1, label: 'S1' }],
      measures: { m1: [0, 1000] },
      systems: { '1': [0, 1000] },
      notes: [['n1', 'm1', 1, 0, 500, 69]],
    },
  });
  assert.equal(organBtn.classList.contains('active'), true);
  assert.equal(harpBtn.classList.contains('active'), false);
});

test('offline audio handles delayed scheduler callbacks, overlay redraws, and lazy bar SVG mounts during playback', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const $ = (id) => root.querySelector('#' + id);
  const storage = new Map();
  for (const id of [
    'stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-zones', 'stat-acc',
    'save-status', 'sync-status', 'zone-active-id', 'zone-integrity-badge', 'filter-count', 'copy-status',
  ]) {
    body.append(new MockElement('span', { id }));
  }
  body.append(new MockElement('div', { id: 'inspector-row', classes: ['is-hidden'] }));
  body.append(new MockElement('div', { id: 'zone-toolbar', classes: ['is-hidden'] }));
  body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  body.append(new MockElement('textarea', { id: 'export-text' }));
  body.append(new MockElement('textarea', { id: 'cli-handoff-cmd' }));
  body.append(new MockElement('button', { id: 'toggle-audio-btn', textContent: '♪ 1×' }));
  const audioRow = body.append(new MockElement('div', { id: 'audio-row', classes: ['is-hidden'] }));
  const stopBtn = audioRow.append(new MockElement('button', { id: 'audio-stop-btn' }));
  audioRow.append(new MockElement('span', { id: 'audio-status' }));
  audioRow.append(new MockElement('span', { id: 'audio-stale-badge', classes: ['is-hidden'] }));
  audioRow.append(new MockElement('div', { id: 'audio-speed-seg' }));
  audioRow.append(new MockElement('div', { id: 'audio-timbre-seg' }));
  const loopCb = audioRow.append(new MockElement('input', { id: 'audio-loop-toggle' }));
  loopCb.checked = false;
  audioRow.append(new MockElement('div', { id: 'audio-staves-wrap' }));

  const fullPanel = body.append(new MockElement('details', { id: 'full-page-facs-panel' }));
  const pageStage = fullPanel.append(new MockElement('div', { classes: ['facs-stage'], dataset: { facsScope: 'page', cropBox: '0,0,1000,1000' } }));
  const pageZoneSvg = pageStage.append(new MockElement('svg', { classes: ['facs-zones-svg'], dataset: { facsScope: 'page' } }));

  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
  }));
  const playSysBtn = sec1.append(new MockElement('button', { classes: ['play-btn'], dataset: { action: 'play-system', system: '1' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));

  const sysSvg = sec1.append(new MockElement('svg', { classes: ['verovio-svg'], dataset: { vrvKind: 'system', system: '1' } }));
  const sysPm = sysSvg.append(new MockElement('g', { classes: ['page-margin'] }));
  const sysG = sysPm.append(new MockElement('g', { classes: ['system'] }));
  const measG = sysG.append(new MockElement('g', { classes: ['measure'], dataset: { meiId: 'm1' } }));
  const sysNote1 = measG.append(new MockElement('g', { classes: ['note'], dataset: { meiId: 'n1' } }));
  measG.append(new MockElement('g', { classes: ['note'], dataset: { meiId: 'n2' } }));

  const card1 = sec1.append(new MockElement('article', {
    classes: ['bar-card'],
    dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
  }));
  card1.append(new MockElement('textarea', { classes: ['bar-note'] }));
  const barHost = card1.append(new MockElement('div', {
    classes: ['vrv-wrap', 'vrv-measure-host'],
    dataset: { vrvMeasureId: 'm1', system: '1', viewbox: '0 0 1000 500' },
  }));

  // Give MockElement deep cloneNode support for mountBarSvg testing
  const cloneMock = (node) => {
    const copy = new MockElement(node.tagName.toLowerCase(), {
      id: node.id,
      classes: [...node.classList._set],
      dataset: { ...node.dataset },
      attrs: { ...node.attrs },
      value: node.value,
    });
    copy.textContent = node.textContent;
    for (const ch of node.children) copy.append(cloneMock(ch));
    copy.cloneNode = () => cloneMock(copy);
    return copy;
  };
  measG.cloneNode = () => cloneMock(measG);

  const scheduled = [];
  let fakeNow = 10.0;
  let rafCallback = null;
  let intervalCallback = null;
  let ioCallbacks = [];

  class FakeAudioParam {
    constructor() { this.value = 0; }
    setValueAtTime(v) { this.value = v; }
    linearRampToValueAtTime() {}
    exponentialRampToValueAtTime() {}
    cancelScheduledValues() {}
  }
  class FakeAudioContext {
    constructor() { this.state = 'running'; this.destination = {}; }
    get currentTime() { return fakeNow; }
    async resume() { this.state = 'running'; }
    createGain() { return { gain: new FakeAudioParam(), connect() {}, disconnect() {} }; }
    createOscillator() {
      const osc = {
        frequency: new FakeAudioParam(),
        start(t) { this.startedAt = t; },
        stop(t) { this.stoppedAt = t; },
        connect() {},
        disconnect() {},
      };
      scheduled.push(osc);
      return osc;
    }
  }
  class FakeIntersectionObserver {
    constructor(cb) { ioCallbacks.push(cb); }
    observe() {}
    unobserve() {}
  }

  const doc = {
    body,
    getElementById: $,
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    createElement: (tag) => new MockElement(tag),
    createElementNS: (_, tag) => new MockElement(tag),
    createTextNode: (txt) => new MockElement('#text', { textContent: txt }),
    addEventListener: (type, cb) => root.addEventListener(type, cb),
  };

  loadInternals({
    document: doc,
    AudioContext: FakeAudioContext,
    IntersectionObserver: FakeIntersectionObserver,
    requestAnimationFrame: (cb) => { rafCallback = cb; return 1; },
    cancelAnimationFrame: () => { rafCallback = null; },
    setInterval: (cb) => { intervalCallback = cb; return 1; },
    clearInterval: () => { intervalCallback = null; },
    localStorage: { getItem: (k) => storage.get(k) || null, setItem: (k, v) => storage.set(k, v) },
    __REVIEW_META__: {
      review_id: 'audio_edge_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      has_audio: true,
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'view' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1"/>' },
      measures: { m1: '<measure xml:id="m1" n="1"/>' },
    },
    __REVIEW_FACS_DATA__: {
      surface_id: 's1', has_facsimile: true, width: 1000, height: 1000,
      zones: [{ zone_id: 'z1', ulx: 10, uly: 10, lrx: 200, lry: 200, system: 1 }],
      measures: [{ measure_id: 'm1', measure_n: '1', system: 1, facs_zone_id: 'z1' }],
    },
    __REVIEW_AUDIO_DATA__: {
      has_audio: true,
      staves: [{ n: 1, label: 'S1' }],
      measures: { m1: [0, 1000] },
      systems: { '1': [0, 1000] },
      notes: [
        ['n1', 'm1', 1, 0, 200, 60],
        ['n2', 'm1', 1, 300, 200, 62],
        ['n3', 'm1', 1, 500, 500, 64],
      ],
    },
  });

  // 1. Start Play Sys: n1 scheduled at 10.04s, zone z1 highlighted, bar SVG not yet mounted
  await playSysBtn.dispatch('click', { stopPropagation() {} });
  assert.equal(scheduled.length, 1);
  assert.equal(sysNote1.classList.contains('vrv-playing'), true);
  assert.equal(pageZoneSvg.querySelector('g.facs-zone').classList.contains('zone-playing'), true);

  // 2. Redrawing facsimile overlays (opening full-page panel) preserves .zone-playing on the newly built node
  fullPanel.open = true;
  await fullPanel.dispatch('toggle');
  const redrawnZone = pageZoneSvg.querySelector('g.facs-zone');
  assert.equal(redrawnZone.classList.contains('zone-playing'), true);

  // 3. Lazy-mounting bar SVG mid-playback highlights the mounted bar SVG AND Stop clears both system and bar SVGs
  ioCallbacks[0]?.([{ isIntersecting: true, target: barHost }]);
  const mountedMeas = barHost.querySelector('g.measure');
  const mountedNote1 = barHost.querySelector('g.note');
  assert.equal(mountedMeas.classList.contains('vrv-measure-playing'), true);
  assert.equal(mountedNote1.classList.contains('vrv-playing'), true);

  // 4. Delayed scheduler callback: jump fakeNow to 10.94s (n2 ended at 10.54s -> MUST be skipped; n3 ends at 11.04s -> MUST end at <= 11.09s, NOT 11.49s!)
  fakeNow = 10.94;
  intervalCallback?.();
  assert.equal(scheduled.length, 2); // n2 skipped, only n3 scheduled!
  assert.ok(scheduled[1].startedAt >= 10.944 && scheduled[1].startedAt <= 10.95);
  assert.ok(scheduled[1].stoppedAt <= 11.10, 'late note must not overrun its score end time: ' + scheduled[1].stoppedAt);

  // 5. Delayed callback past duration in loop mode wraps cleanly without firing stale notes from iteration 1
  loopCb.checked = true;
  await loopCb.dispatch('change');
  fakeNow = 15.0;
  intervalCallback?.();
  assert.equal(scheduled.length, 3); // fresh iteration-2 n1 scheduled at ~15.05s
  assert.ok(scheduled[2].startedAt >= 15.04 && scheduled[2].startedAt <= 15.06);

  // 6. Stop clears .vrv-playing, .vrv-measure-playing, and .zone-playing across BOTH system SVG, mounted bar SVG, and redrawn overlay
  await stopBtn.dispatch('click');
  assert.equal(sysNote1.classList.contains('vrv-playing'), false);
  assert.equal(mountedNote1.classList.contains('vrv-playing'), false);
  assert.equal(mountedMeas.classList.contains('vrv-measure-playing'), false);
  assert.equal(pageZoneSvg.querySelector('g.facs-zone').classList.contains('zone-playing'), false);
});

if (roundTripFixture) {
  const input = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
  const f = fixture({ originals: input.originals, measureGroups: input.measureGroups });
  const payload = await mixedLegacyExport(f, input.legacyFragment, input.nativeFragment);
  fs.writeFileSync(process.argv[4], JSON.stringify(payload));
}

const OLD_SAVE = '2026-12-17T01:00:00.000Z';
const NEW_SAVE = '2026-12-18T01:00:00.000Z';
const activeReview = (grade, saved_utc) => ({ grades: { m1: { grade } }, saved_utc });
const settleSync = () => new Promise((resolve) => setImmediate(resolve));
const reply = (data) => ({ ok: true, json: async () => data });

test('disk hydration requires activity and protects dirty, newer and untimestamped local reviews', () => {
  const { hasReviewActivity, shouldHydrateFromServer } = loadInternals().internals;
  const old = activeReview('minor', OLD_SAVE);
  const recent = activeReview('pass', NEW_SAVE);
  assert.equal(hasReviewActivity({ grades: { m1: { grade: '', note: ' \n ' } } }), false);
  assert.equal(hasReviewActivity({ system_grades: { 1: { note: 'Check the source' } } }), true);
  assert.equal(hasReviewActivity({ facs_links: { m1: '' } }), true);
  assert.equal(shouldHydrateFromServer({}, undefined, recent, false), true);
  assert.equal(shouldHydrateFromServer({}, OLD_SAVE, recent, false), true);
  assert.equal(shouldHydrateFromServer({}, NEW_SAVE, old, false), false);
  assert.equal(shouldHydrateFromServer({}, NEW_SAVE, recent, false), false);
  assert.equal(shouldHydrateFromServer(old, OLD_SAVE, recent, false), true);
  assert.equal(shouldHydrateFromServer(old, undefined, recent, false), false);
  assert.equal(shouldHydrateFromServer(old, '12', recent, false), false);
  assert.equal(shouldHydrateFromServer(recent, NEW_SAVE, old, false), false);
  assert.equal(shouldHydrateFromServer(recent, NEW_SAVE, recent, false), false);
  assert.equal(shouldHydrateFromServer({}, undefined, recent, true), false);
  assert.equal(shouldHydrateFromServer({}, undefined, { zone_edits: {} }, false), false);
});

test('workbench hydrates newer disk state and preserves XML baselines through reconciliation', async () => {
  const storage = new Map([[STATE_KEY, JSON.stringify(activeReview('minor', OLD_SAVE))]]);
  const disk = {
    ...activeReview('pass', NEW_SAVE),
    meta: { workbench_version: 3, bsb_stem: 'fixture' },
    measure_mei_edits: { m2: '<measure xml:id="m2" label="draft"/>' },
    mei_edit_baselines: { measures: { m2: 'old baseline' }, systems: {} },
  };
  const requests = [];
  const f = fixture({ storage, globals: {
    location: { protocol: 'http:' },
    async fetch(url, options) {
      requests.push([url, options]);
      return reply({ server: true, entry: disk });
    },
  } });
  await settleSync();
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], '/api/review-state?key=' + encodeURIComponent(STATE_KEY));
  assert.equal(requests[0][1].cache, 'no-store');
  assert.equal(f.cards.m1.item.dataset.grade, 'pass');
  assert.equal(f.saved().saved_utc, NEW_SAVE);
  assert.deepEqual(f.saved().measure_mei_edits, {});
  assert.equal(f.saved().stale_mei_edits.measures.m2, disk.measure_mei_edits.m2);
  assert.equal(f.$('save-status').textContent, 'Loaded from disk');
  assert.equal(f.$('save-status').classList.contains('pass'), true);
});

test('workbench backfills legacy storage only when safe and makes no follow-up calls on static origins', async () => {
  for (const [protocol, probe, expectedCalls] of [
    ['http:', () => reply({ server: true, entry: null }), 2],
    ['https:', () => reply({ server: true, entry: activeReview('pass', NEW_SAVE) }), 1],
    ['http:', () => ({ ok: false }), 1],
    ['http:', () => ({ ok: true, json: async () => { throw new Error('HTML'); } }), 1],
    ['http:', () => reply({ server: false }), 1],
    ['http:', () => { throw new Error('offline'); }, 1],
    ['file:', () => { throw new Error('unexpected probe'); }, 0],
  ]) {
    const calls = [];
    const storage = new Map([[STATE_KEY, JSON.stringify(activeReview('minor'))]]);
    const f = fixture({ storage, globals: {
      location: { protocol },
      async fetch(url, options) {
        calls.push([url, options]);
        if (options.method === 'POST') return reply({ server: true, ok: true, stored_keys: [STATE_KEY] });
        return probe();
      },
    } });
    await settleSync();
    assert.equal(f.cards.m1.item.dataset.grade, 'minor');
    assert.equal(calls.length, expectedCalls);
    if (expectedCalls === 2) {
      const body = JSON.parse(calls[1][1].body);
      assert.equal(body.mode, 'merge');
      assert.equal(body.entries[STATE_KEY].grades.m1.grade, 'minor');
      assert.match(f.$('save-status').textContent, /^Disk synced/);
    } else {
      assert.equal(f.$('save-status').classList.contains('major'), false);
      if (protocol !== 'https:') {
        await f.importJson(activeReview('major'));
        f.windowListeners.get('pagehide')();
        assert.equal(calls.length, expectedCalls);
        assert.ok(f.saved().saved_utc);
      }
    }
  }
});

test('workbench protects saves during the probe and flushes only the last debounced change on pagehide', async () => {
  let finishProbe;
  const posts = [];
  const f = fixture({ globals: {
    location: { protocol: 'http:' },
    fetch(_url, options) {
      return new Promise((resolve) => {
        if (options.method === 'POST') posts.push({ options, resolve });
        else finishProbe = resolve;
      });
    },
  } });
  await f.importJson(activeReview('minor'));
  finishProbe(reply({ server: true, entry: activeReview('major', '2099-12-19T00:00:00.000Z') }));
  await settleSync();
  assert.equal(posts.length, 1);
  assert.equal(f.saved().grades.m1.grade, 'minor');
  assert.equal(JSON.parse(posts[0].options.body).payload.grades.m1.grade, 'minor');

  await f.importJson(activeReview('pass'));
  await f.importJson({ grades: {} });
  assert.equal(posts.length, 1);
  f.windowListeners.get('pagehide')();
  assert.equal(posts.length, 2);
  assert.equal(posts[1].options.keepalive, true);
  const clear = JSON.parse(posts[1].options.body);
  assert.equal(clear.clear, true);
  assert.equal(clear.storage_key, STATE_KEY);
  assert.equal(clear.saved_utc, f.saved().saved_utc);
  assert.deepEqual(clear.payload.mei_edit_baselines, { measures: {}, systems: {} });

  posts[1].resolve({ ok: false });
  await settleSync();
  assert.equal(f.$('save-status').textContent, 'Disk sync failed (saved locally)');
  posts[0].resolve(reply({ server: true, ok: true }));
  await settleSync();
  assert.equal(f.$('save-status').textContent, 'Disk sync failed (saved locally)');
  assert.deepEqual(f.saved().grades, {});
});

test('workbench keeps a newer local clear on reload, pushes clear to disk, and shows ready status on clean pages', async () => {
  // Newer local clear (NEW_SAVE) must NOT resurrect older disk entry (OLD_SAVE), and must propagate clear:true.
  const calls = [];
  const clearedLocal = { grades: {}, system_grades: {}, saved_utc: NEW_SAVE };
  const f1 = fixture({
    storage: new Map([[STATE_KEY, JSON.stringify(clearedLocal)]]),
    globals: {
      location: { protocol: 'http:' },
      async fetch(url, options) {
        calls.push([url, options]);
        if (options.method === 'POST') return reply({ server: true, ok: true, removed_keys: [STATE_KEY] });
        return reply({ server: true, entry: activeReview('minor', OLD_SAVE) });
      },
    },
  });
  await settleSync();
  assert.equal(calls.length, 2);
  assert.deepEqual(f1.saved().grades, {});
  const clearPost = JSON.parse(calls[1][1].body);
  assert.equal(clearPost.clear, true);
  assert.equal(clearPost.saved_utc, NEW_SAVE);
  assert.match(f1.$('save-status').textContent, /^Disk synced/);

  // Clean unreviewed page with empty disk shows Disk sync ready.
  const f2 = fixture({
    globals: {
      location: { protocol: 'http:' },
      async fetch() { return reply({ server: true, entry: null }); },
    },
  });
  await settleSync();
  assert.equal(f2.$('save-status').textContent, 'Disk sync ready');
  assert.equal(f2.$('save-status').classList.contains('pass'), true);
});

test('position prefs, flagged-first sort, position filter, and Staff Ruler SVG overlay', async () => {
  const { internals } = loadInternals();
  assert.deepEqual(
    { ...internals.sanitizePositionPrefs({ sort: 'bogus', ruler: 'on' }, { sort: 'flagged', ruler: 'off' }) },
    { sort: 'flagged', ruler: 'on' }
  );

  // Build minimal DOM fixture with <main>, .bar-grid, #review-position-data, and .facs-ruler-svg
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  const $ = (id) => root.querySelector('#' + id);
  const el = (parent, tag, options) => parent.append(new MockElement(tag, options));
  for (const [tag, id] of [
    ['div', 'inspector-row'], ['div', 'sync-status'], ['span', 'save-status'], ['span', 'filter-count'],
    ['span', 'stat-sys'], ['select', 'filter-select'], ['select', 'copy-format'], ['textarea', 'export-text'],
    ['button', 'show-all-btn'], ['button', 'import-btn'], ['input', 'import-input'], ['button', 'export-btn'],
    ['div', 'filter-empty-state'], ['div', 'stale-drafts-banner'], ['button', 'keep-stale-drafts-btn'],
    ['button', 'discard-stale-drafts-btn'], ['textarea', 'cli-handoff-cmd'], ['div', 'zone-toolbar'],
    ['button', 'toggle-sort-btn'], ['button', 'toggle-ruler-btn'],
  ]) el(body, tag, { id });
  $('filter-select').value = 'all';
  el($('stale-drafts-banner'), 'span', { dataset: { staleDraftsText: '' } });

  const main = el(body, 'main');
  const makeSys = (sn, origIdx, posFlagged, posScore, bars) => {
    const sec = el(main, 'section', {
      classes: ['system-block'],
      dataset: { system: String(sn), origIndex: String(origIdx), posFlagged, posScore: String(posScore), barRange: 'mm.1-2' },
    });
    el(sec, 'button', { dataset: { action: 'pass-all-bars' } });
    el(sec, 'button', { dataset: { action: 'toggle-sys-bars' } });
    el(sec, 'textarea', { classes: ['sys-note'] });
    const stage = el(sec, 'div', { classes: ['facs-stage'], dataset: { facsScope: 'system', system: String(sn), cropBox: '0,0,500,300' } });
    el(stage, 'svg', { classes: ['facs-ruler-svg'], dataset: { facsScope: 'system', system: String(sn) } });
    const grid = el(sec, 'div', { classes: ['bar-grid'] });
    for (const [bIdx, mid, pf, ps] of bars) {
      const card = el(grid, 'article', {
        classes: ['bar-card'],
        dataset: { barId: mid, measureN: String(bIdx + 1), system: String(sn), origIndex: String(bIdx), flagged: '0', posFlagged: pf, posScore: String(ps) },
      });
      el(card, 'textarea', { classes: ['bar-note'] });
    }
    return { sec, grid, stage };
  };

  // System 1 is clean (score 0.95); System 2 has m4 flagged (score 0.21) after clean m3 (0.91).
  const s1 = makeSys(1, 0, '0', 1.0, [[0, 'm1', '0', 0.95], [1, 'm2', '0', 0.96]]);
  const s2 = makeSys(2, 1, '1', 0.21, [[0, 'm3', '0', 0.91], [1, 'm4', '1', 0.21]]);

  const posScript = el(body, 'script', { id: 'review-position-data' });
  posScript.textContent = JSON.stringify({
    threshold: 0.70,
    flagged_measure_count: 1,
    measures: {
      m4: {
        measure_id: 'm4', system: 2, flagged: true, min_score: 0.21, flagged_note_count: 1,
        flagged_notes: [{ note_id: 'n1', pitch: 'c4', surf_x: 200, surf_y_enc: 120, surf_y_best: 110 }],
      },
    },
    rulers_by_system: {
      '2': {
        system: 2,
        staves: [{
          staff_n: 1, clef: 'C3', median_spacing: 18,
          line_labels: ['g4', 'e4', 'c4', 'a3', 'f3'],
          lines: [
            [[10, 80], [490, 80]],
            [[10, 98], [490, 98]],
            [[10, 116], [490, 116]],
            [[10, 134], [490, 134]],
            [[10, 152], [490, 152]],
          ],
        }],
      },
    },
  });

  const storage = new Map();
  const doc = {
    body,
    documentElement: root,
    getElementById: $,
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    createElement: (tag) => new MockElement(tag),
    createElementNS: (_, tag) => new MockElement(tag),
    addEventListener: (type, cb) => root.addEventListener(type, cb),
  };
  const origScript = el(body, 'script', { id: 'review-orig-mei-data' });
  origScript.textContent = JSON.stringify({ systems: {}, measures: {} });
  const facsScript = el(body, 'script', { id: 'review-facs-data' });
  facsScript.textContent = JSON.stringify({ width: 500, height: 300, zones: [], measures: [], system_crops: {} });
  const audioScript = el(body, 'script', { id: 'review-audio-data' });
  audioScript.textContent = JSON.stringify({ has_audio: false });

  loadInternals({
    __REVIEW_META__: { review_id: 'pos-test', bsb_stem: 'bsb_pos', printed_page: 1, defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm', zones: 'view' } },
    document: doc,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => { storage.set(k, String(v)); },
    },
  });

  // 1. Default sort = 'flagged': System 2 moves before System 1, and m4 moves before m3!
  assert.equal(body.dataset.sort, 'flagged');
  assert.deepEqual(main.children.map((c) => c.dataset.system), ['2', '1']);
  assert.deepEqual(s2.grid.children.map((c) => c.dataset.barId), ['m4', 'm3']);

  // 2. Clicking #toggle-sort-btn restores score order
  await $('toggle-sort-btn').dispatch('click');
  assert.equal(body.dataset.sort, 'score');
  assert.deepEqual(main.children.map((c) => c.dataset.system), ['1', '2']);
  assert.deepEqual(s2.grid.children.map((c) => c.dataset.barId), ['m3', 'm4']);

  // 3. Position-flagged filter hides clean bars/systems and keeps only m4 / System 2
  $('filter-select').value = 'position';
  await $('filter-select').dispatch('change');
  assert.equal(s1.sec.classList.contains('is-hidden'), true);
  assert.equal(s2.sec.classList.contains('is-hidden'), false);
  assert.equal(s2.grid.children.find((c) => c.dataset.barId === 'm3').classList.contains('is-hidden'), true);
  assert.equal(s2.grid.children.find((c) => c.dataset.barId === 'm4').classList.contains('is-hidden'), false);

  // 4. Staff Ruler SVG defaults to 'on' with polylines + labels + red/green target circles, and toggles via button & 'g' key
  assert.equal(body.dataset.ruler, 'on');
  const rulerSvg = s2.stage.querySelector('.facs-ruler-svg');
  assert.ok(rulerSvg.children.some((c) => c.tagName === 'POLYLINE' && c.classList.contains('ruler-line')));
  assert.ok(rulerSvg.children.some((c) => c.tagName === 'TEXT' && c.textContent === 'c4'));
  assert.ok(rulerSvg.children.some((c) => c.tagName === 'CIRCLE' && c.classList.contains('ruler-mark-enc')));
  assert.ok(rulerSvg.children.some((c) => c.tagName === 'CIRCLE' && c.classList.contains('ruler-mark-best')));

  await $('toggle-ruler-btn').dispatch('click');
  assert.equal(body.dataset.ruler, 'off');
  assert.equal(rulerSvg.children.length, 0);

  await root.dispatch('keydown', { key: 'g', target: body });
  assert.equal(body.dataset.ruler, 'on');
  assert.ok(rulerSvg.children.length > 0);

  // 5. Changing view prefs (e.g. layout 'l') must NOT detach/re-append bar-cards or systems
  let detachCount = 0;
  const origRemove = s2.grid.children[0].remove.bind(s2.grid.children[0]);
  s2.grid.children[0].remove = () => { detachCount++; return origRemove(); };
  await root.dispatch('keydown', { key: 'l', target: body });
  assert.equal(detachCount, 0);
});

test('dwell seconds, target-hash staleness, bulk_pass, note_resolved, and isolated prefixes', () => {
  const { internals } = loadInternals();
  assert.equal(internals.accumulateDwellSeconds(1.2, 500), 1.7);
  assert.equal(internals.accumulateDwellSeconds(0, 120000), 60);
  assert.equal(internals.checkTargetStaleness({ target_sha256: 'aaa' }, 'bbb'), true);
  assert.equal(internals.checkTargetStaleness({ target_sha256: 'aaa' }, 'aaa'), false);
  assert.equal(internals.evaluateNoteBlocking({ grade: 'pass', note: 'check' }), true);
  assert.equal(internals.evaluateNoteBlocking({ grade: 'pass', note: 'check', note_resolved: true }), false);
  const stale = internals.reconcileSavedState(
    { grades: { m1: { grade: 'pass', note: 'keep me', target_sha256: 'old' } } },
    { measureTargetHashes: { m1: 'new' } },
  );
  assert.equal(stale.grades.m1.note, 'keep me');
  assert.equal(stale.grades.m1.stale, true);
  const bulk = internals.normalizeGradeRecord({ grade: 'pass', grading_method: 'bulk_pass', seconds: 0 });
  assert.equal(bulk.grading_method, 'bulk_pass');
  assert.match(WORKBENCH_SRC, /ddt-01-calibration-v1:|STORAGE_PREFIX/);
  assert.match(WORKBENCH_SRC, /grading_method: method/);
  assert.match(WORKBENCH_SRC, /ALLOW_LEGACY_KEYS/);
  assert.throws(
    () => internals.parseImportPayload({ grades: { m1: { grade: 'pass', note: '', note_resolved: 'false' } } }),
    /note_resolved must be a boolean/,
  );
  assert.throws(
    () => internals.parseImportPayload({ grades: { m1: { grade: 'pass', note: '', seconds: 'oops' } } }),
    /seconds must be a finite number/,
  );
  assert.throws(
    () => internals.parseImportPayload(
      { storage_prefix: 'ddt-01-calibration-v1:demo:', grades: { m1: { grade: 'pass', note: '' } } },
      { storage_prefix: 'ddt-01-review-v2:' },
    ),
    /storage_prefix/,
  );
  assert.match(WORKBENCH_SRC, /addEventListener\('blur'/);
  assert.match(WORKBENCH_SRC, /dwell\.bar/);
  assert.match(WORKBENCH_SRC, /dwell\.system/);
  const obsolete = internals.reconcileSavedState(
    {
      meta: { mei_sha256: 'oldmei' },
      grades: { gone: { grade: 'minor', note: 'keep deleted', target_sha256: '' } },
      system_grades: { '9': { grade: 'major', note: 'keep sys' } },
    },
    { validBarIds: new Set(['m1']), validSysIds: new Set(['1']), meiSha256: 'newmei', measureTargetHashes: { m1: 'h1' }, systemTargetHashes: { '1': 's1' } },
  );
  assert.equal(obsolete.grades.gone.stale, true);
  assert.equal(obsolete.grades.gone.obsolete, true);
  assert.equal(obsolete.grades.gone.note, 'keep deleted');
  assert.equal(obsolete.system_grades['9'].obsolete, true);
});

test('dwell lifecycle pauses idempotently and persists pagehide seconds', async () => {
  let now = 1_000_000;
  const dateNow = Date.now;
  Date.now = () => now;
  try {
    const root = new MockElement('html');
    const body = root.append(new MockElement('body'));
    for (const id of ['stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-acc', 'copy-status']) {
      body.append(new MockElement('span', { id }));
    }
    body.append(new MockElement('button', { id: 'toggle-raw-btn' }));
    body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
    body.append(new MockElement('select', { id: 'copy-format', value: 'text' }));
    body.append(new MockElement('textarea', { id: 'export-text' }));
    body.append(new MockElement('input', { id: 'import-input' }));
    const sec1 = body.append(new MockElement('section', {
      classes: ['system-block'],
      dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
    }));
    sec1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { sysEditedBadge: '' } }));
    const sysPass = sec1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { sysGrade: 'pass' } }));
    sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
    sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
    sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));
    const sysDrawer = sec1.append(new MockElement('div', { classes: ['code-drawer'], dataset: { targetKind: 'system', targetId: '1' } }));
    sysDrawer.append(new MockElement('pre', { dataset: { meiView: '' } }));
    sysDrawer.append(new MockElement('textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } }));
    sysDrawer.append(new MockElement('button', { dataset: { action: 'toggle-edit' } }));
    sysDrawer.append(new MockElement('button', { classes: ['is-hidden'], dataset: { action: 'reset-mei' } }));
    sysDrawer.append(new MockElement('button', { dataset: { action: 'expand-mei' } }));
    sysDrawer.append(new MockElement('button', { dataset: { action: 'copy-mei' } }));
    sysDrawer.append(new MockElement('span', { dataset: { xmlStatus: '' } }));
    const card1 = sec1.append(new MockElement('article', {
      classes: ['bar-card'],
      dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
    }));
    card1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { editedBadge: '' } }));
    const passBtn = card1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { grade: 'pass' } }));
    card1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { grade: 'minor' } }));
    card1.append(new MockElement('textarea', { classes: ['bar-note'] }));
    const drawer1 = card1.append(new MockElement('div', { classes: ['code-drawer'], dataset: { targetKind: 'measure', targetId: 'm1' } }));
    drawer1.append(new MockElement('pre', { dataset: { meiView: '' } }));
    drawer1.append(new MockElement('textarea', { classes: ['is-hidden'], dataset: { meiEditor: '' } }));
    drawer1.append(new MockElement('button', { dataset: { action: 'toggle-edit' } }));
    drawer1.append(new MockElement('button', { classes: ['is-hidden'], dataset: { action: 'reset-mei' } }));
    drawer1.append(new MockElement('button', { dataset: { action: 'expand-mei' } }));
    drawer1.append(new MockElement('button', { dataset: { action: 'copy-mei' } }));
    drawer1.append(new MockElement('span', { dataset: { xmlStatus: '' } }));

    const storage = new Map();
    const localStorage = {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    };
    const docListeners = new Map();
    const winListeners = new Map();
    const doc = {
      body,
      hidden: false,
      hasFocus: () => true,
      getElementById: (id) => root.querySelector('#' + id),
      querySelectorAll: (sel) => root.querySelectorAll(sel),
      querySelector: (sel) => root.querySelector(sel),
      addEventListener: (type, fn) => {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    };
    class MockDOMParser {
      parseFromString() { return { querySelector: () => null }; }
    }
    const { ctx } = loadInternals({
      document: doc,
      localStorage,
      DOMParser: MockDOMParser,
      Date,
      addEventListener: (type, fn) => {
        if (!winListeners.has(type)) winListeners.set(type, []);
        winListeners.get(type).push(fn);
      },
      __REVIEW_META__: {
        review_id: 'review_test',
        bsb_stem: 'bsb00023110_00082',
        printed_page: 62,
        total_systems: 1,
        total_bars: 1,
        mei_sha256: 'abc',
        measure_target_hashes: { m1: 'h1' },
        system_target_hashes: { '1': 's1' },
        defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm' },
      },
      __REVIEW_ORIG_MEI__: {
        systems: { '1': '<measure xml:id="m1" n="1"><note pname="c"/></measure>' },
        measures: { m1: '<measure xml:id="m1" n="1"><note pname="c"/></measure>' },
      },
    });
    ctx.window = ctx;
    await card1.click();
    now += 1500;
    for (const fn of winListeners.get('blur') || []) fn();
    for (const fn of winListeners.get('blur') || []) fn();
    doc.hidden = true;
    for (const fn of docListeners.get('visibilitychange') || []) fn();
    await passBtn.click();
    const stateKey = [...storage.keys()].find((k) => k.includes('review_test')) || [...storage.keys()][0];
    const afterPause = JSON.parse(storage.get(stateKey) || '{}');
    const pausedSeconds = Number(afterPause.grades?.m1?.seconds || 0);
    assert.ok(pausedSeconds >= 1.5);
    now += 5000;
    doc.hidden = false;
    for (const fn of winListeners.get('focus') || []) fn();
    for (const fn of docListeners.get('visibilitychange') || []) fn();
    now += 700;
    await passBtn.click();
    await sysPass.click();
    now += 400;
    for (const fn of winListeners.get('pagehide') || []) fn();
    const saved = JSON.parse(storage.get(stateKey) || '{}');
    assert.ok(Number(saved.grades.m1.seconds) >= pausedSeconds);
    assert.ok(saved.system_grades?.['1']?.seconds >= 0);
  } finally {
    Date.now = dateNow;
  }
});

test('file import preserves stale mei_sha256 and obsolete grades in stats; idle pagehide skips saveState', async () => {
  const root = new MockElement('html');
  const body = root.append(new MockElement('body'));
  for (const id of ['stat-sys', 'stat-graded', 'stat-pass', 'stat-minor', 'stat-major', 'stat-edits', 'stat-acc', 'copy-status']) {
    body.append(new MockElement('span', { id }));
  }
  body.append(new MockElement('button', { id: 'toggle-raw-btn' }));
  body.append(new MockElement('select', { id: 'filter-select', value: 'all' }));
  const copyFormat = body.append(new MockElement('select', { id: 'copy-format', value: 'text' }));
  const exportText = body.append(new MockElement('textarea', { id: 'export-text' }));
  const importInput = body.append(new MockElement('input', { id: 'import-input' }));
  const sec1 = body.append(new MockElement('section', {
    classes: ['system-block'],
    dataset: { system: '1', barRange: 'm. 1', flagged: '0', kb: '0', events: '0' },
  }));
  sec1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { sysEditedBadge: '' } }));
  sec1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { sysGrade: 'pass' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'pass-all-bars' } }));
  sec1.append(new MockElement('button', { dataset: { action: 'toggle-sys-bars' } }));
  sec1.append(new MockElement('textarea', { classes: ['sys-note'] }));
  const card1 = sec1.append(new MockElement('article', {
    classes: ['bar-card'],
    dataset: { barId: 'm1', measureN: '1', system: '1', flagged: '0', kb: '0', events: '0' },
  }));
  card1.append(new MockElement('span', { classes: ['edited-pill', 'is-hidden'], dataset: { editedBadge: '' } }));
  card1.append(new MockElement('button', { classes: ['grade-btn'], dataset: { grade: 'pass' } }));
  card1.append(new MockElement('textarea', { classes: ['bar-note'] }));

  const storage = new Map();
  let setCalls = 0;
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => { setCalls += 1; storage.set(k, String(v)); },
  };
  const winListeners = new Map();
  const doc = {
    body,
    hidden: false,
    hasFocus: () => true,
    getElementById: (id) => root.querySelector('#' + id),
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    querySelector: (sel) => root.querySelector(sel),
    addEventListener: () => {},
  };
  const { ctx } = loadInternals({
    document: doc,
    localStorage,
    alert: () => {},
    DOMParser: class { parseFromString() { return { querySelector: () => null }; } },
    addEventListener: (type, fn) => {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    __REVIEW_META__: {
      review_id: 'review_test',
      bsb_stem: 'bsb00023110_00082',
      printed_page: 62,
      total_systems: 1,
      total_bars: 1,
      mei_sha256: 'new_mei_hash',
      measure_target_hashes: { m1: 'h1_new' },
      system_target_hashes: { '1': 's1_new' },
      defaults: { layout: 'stacked', scope: 'both', raw: 'hidden', code: 'mei', zoom: 'm' },
    },
    __REVIEW_ORIG_MEI__: {
      systems: { '1': '<measure xml:id="m1" n="1"/>' },
      measures: { m1: '<measure xml:id="m1" n="1"/>' },
    },
  });
  ctx.window = ctx;

  // Idle pagehide MUST NOT write to localStorage (prevents clobbering newer disk state).
  const beforeIdleWrites = setCalls;
  for (const fn of winListeners.get('pagehide') || []) fn();
  assert.equal(setCalls, beforeIdleWrites);

  // Import a snapshot from an older MEI revision containing an obsolete bar with a major issue.
  const importedJson = JSON.stringify({
    meta: { bsb_stem: 'bsb00023110_00082', mei_sha256: 'old_mei_hash' },
    grades: {
      m1: { grade: 'pass', note: '', target_sha256: 'h1_old' },
      m999: { grade: 'major', note: 'removed bar', target_sha256: 'h999_old' },
    },
  });
  importInput.files = [{ text: async () => importedJson }];
  await importInput.dispatch('change');

  copyFormat.value = 'json';
  await copyFormat.dispatch('change');
  const exported = JSON.parse(exportText.value);
  assert.equal(exported.meta.mei_sha256, 'old_mei_hash');
  assert.equal(exported.grades.m1.stale, true);
  assert.equal(exported.grades.m999.obsolete, true);
  assert.equal(exported.summary.obsolete_targets, 1);
  assert.equal(exported.summary.stale_targets, 2);
  assert.equal(exported.summary.major, 1);
  assert.equal(exported.summary.unresolved_notes, 1);
  assert.equal(exported.summary.issues, 4);

  copyFormat.value = 'text';
  await copyFormat.dispatch('change');
  assert.match(exportText.value, /obsolete targets: 1/);
});
