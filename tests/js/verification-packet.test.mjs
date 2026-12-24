import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = readFileSync(new URL("../../scripts/ai_editorial_loop/verification_packet.js", import.meta.url), "utf8");
const ctx = vm.createContext({});
vm.runInContext(script, ctx);
const api = ctx.__VERIFICATION_PACKET_INTERNALS__;
const plain = value => JSON.parse(JSON.stringify(value));
const when = "2026-12-24T10:00:00Z";
const item = {
  item_id: "work__bar1", category: "opus_79", priority: true, in_corrected_work: true, has_target_annot: true,
  notes: [{note_id: "n1", pname: "a", oct: 3, written_accid: "f"}, {note_id: "n2", pname: "c", oct: 4}],
  proposed_note_edits: [{note_id: "n1", proposed_pname: "b", proposed_oct: 3}],
  proposed_layer_dsl: [], proposed_measure_dsl: null,
  annotations: [{annot_id: "a1", suggested_action: "rewrite", suggested_text: "Diplomatic longa."}],
};
const extra = {...item, item_id: "work__bar2", category: "cv_extra", priority: false, has_target_annot: false,
  proposed_note_edits: [], annotations: []};
const packet = {packet: "band1_a2_verification", items: [item, extra]};

test("shortcuts stay active on buttons and toggles and stop for text entry or dropdowns", () => {
  const target = (tag, type, contentEditable = false) => ({
    type,
    closest(selector) {
      return selector.split(", ").some(part => part === tag || (contentEditable && part === "[contenteditable=true]"))
        ? this : null;
    },
  });
  assert.equal(api.shortcutBlocked(target("button")), false);
  for (const type of ["checkbox", "radio", "button", "submit"]) {
    assert.equal(api.shortcutBlocked(target("input", type)), false, type);
  }
  for (const [tag, type] of [["input", "text"], ["textarea"], ["select"]]) {
    assert.equal(api.shortcutBlocked(target(tag, type)), true, tag);
  }
  assert.equal(api.shortcutBlocked(target("div", undefined, true)), true);
});

test("header describes the key, mid-bar clefs, and evidence badges", () => {
  const context = {...item, cv_flagged: true, key_sig: {sig: "1f"}, opus_claims: [{raw_omr: "RIGHT"}],
    active_clefs: {entering: {1: {shape: "G", line: 2}, 2: {shape: "C", line: 3}},
      changes: {2: [{shape: "F", line: 4, onset_q: 4}]}}};
  assert.equal(api.scoreContext(context), "Key: 1f · Clefs: St1 G2, St2 C3 → F4");
  assert.deepEqual(plain(api.statusBadges(context)), ["PRIORITY", "CORRECTED WORK", "FALSE ANNOT", "CV FLAGGED", "RAW OMR RIGHT"]);
  assert.doesNotMatch(api.statusBadges({...context, category: "opus_107_m181"}).join(" "), /FALSE ANNOT/);
});

test("CV-only bars have no proposed fix and allow a confirmed custom pitch", () => {
  assert.throws(() => api.buildDecision(extra, "apply_fix", {accidentals_verified: true}), /Enter an edit/);
  assert.equal(api.buildDecision(extra, "keep_published").status, "keep_published");
  const noteEdit = {note_id: "n1", pname: "e", oct: 3, accid_mode: "keep"};
  const custom = api.buildDecision(extra, "apply_custom", {accidentals_verified: true, note_edits: [noteEdit]});
  assert.deepEqual(plain(custom.note_edits), [noteEdit]);
});

test("filter tabs use category, priority, annotation, and review state", () => {
  const match = (key, decisions = {}) => plain(api.filterItems(packet.items, key, decisions).map(row => row.item_id));
  assert.deepEqual(match("priority"), [item.item_id]);
  assert.deepEqual(match("corrected"), [item.item_id]);
  assert.deepEqual(match("annotations"), [item.item_id]);
  assert.deepEqual(match("extra"), [extra.item_id]);
  assert.deepEqual(match("all"), [item.item_id, extra.item_id]);
  assert.deepEqual(match("unreviewed", {
    [item.item_id]: {status: "keep_published"}, [extra.item_id]: {status: "deferred"},
  }), [extra.item_id]);
});

test("pitch and structural confirmations require explicit accidental verification", () => {
  assert.throws(() => api.buildDecision(item, "apply_fix"), /Accidentals verified/);
  const proposed = api.buildDecision(item, "apply_fix", {accidentals_verified: true}, when);
  assert.deepEqual(plain(proposed.note_edits), [{note_id: "n1", pname: "b", oct: 3, accid_mode: "keep"}]);
  const structural = {...item, proposed_note_edits: [], proposed_layer_dsl: [{staff_n: "2", layer_n: "1", dsl: "c3:2"}]};
  assert.throws(() => api.buildDecision(structural, "apply_fix", {accidentals_verified: "true"}), /Accidentals verified/);
  assert.throws(() => api.buildDecision(item, "apply_custom", {custom_measure_dsl: {"2": ["c3:2"]}}), /Accidentals verified/);
});

test("buildNoteEdits ignores untouched notes and records explicit accidental actions", () => {
  const untouched = {note_id: "n1", pname: "a", oct: 3, accid_mode: "keep"};
  assert.deepEqual(plain(api.buildNoteEdits(item, [untouched, {note_id: "n2", pname: "D", oct: " 4 ", accid_mode: "n"}])),
    [{note_id: "n2", pname: "d", oct: 4, accid_mode: "n"}]);
  assert.deepEqual(plain(api.buildNoteEdits(item, [{...untouched, accid_mode: "none"}])),
    [{...untouched, accid_mode: "none"}]);
  assert.throws(() => api.buildNoteEdits(item, [untouched, untouched]), /repeated/);
  assert.throws(() => api.buildNoteEdits(item, [{...untouched, oct: 10}]), /Invalid/);
  assert.throws(() => api.buildDecision(item, "apply_fix", {note_edits: [{...untouched, pname: "d"}],
    accidentals_verified: true}), /Confirm Custom Edit/);
});

test("annotation choices are explicit and a false alarm does not accept a prefilled deletion", () => {
  const proposed = api.buildDecision(item, "apply_fix", {accidentals_verified: true}, when);
  assert.deepEqual(plain(proposed.annot_actions), [{annot_id: "a1", action: "rewrite", text: "Diplomatic longa."}]);
  assert.deepEqual(plain(api.buildDecision(item, "keep_published").annot_actions), []);
  const keep = api.buildDecision(item, "keep_published", {annot_actions: [{annot_id: "a1", action: "keep_human"}]});
  assert.equal(keep.annot_actions[0].action, "keep_human");
  assert.throws(() => api.buildAnnotActions(item, [{annot_id: "a1", action: "rewrite", text: "  "}]), /replacement/);
});

test("state updates, import and export preserve manual note and annotation decisions", () => {
  const decision = api.buildDecision(item, "apply_custom", {
    accidentals_verified: true,
    optical_override: true,
    note_edits: [{note_id: "n1", pname: "g", oct: 3, accid_mode: "s"}],
    annot_actions: [{annot_id: "a1", action: "delete"}],
    human_note: "  Confirmed on the print.  ",
  }, when);
  const empty = {};
  const decisions = api.applyDecision(empty, item.item_id, decision);
  assert.deepEqual(empty, {});
  const exported = api.exportDecisions(packet, decisions, when);
  assert.deepEqual(plain(api.importDecisions(packet, exported)), plain(decisions));
  assert.equal(JSON.parse(exported).decisions[item.item_id].human_note, "Confirmed on the print.");
  assert.throws(() => api.importDecisions({...packet, packet: "other"}, exported), /for this packet/);
  assert.throws(() => api.importDecisions(packet, exported.replace("work__bar1", "unknown")), /Invalid decision/);
  assert.equal(api.mergeDecisions(decisions, {[item.item_id]: {...decision, decided_utc: "2020-01-01T00:00:00Z"}})[item.item_id], decision);
});

test("script can be embedded without a closing script tag", () => {
  assert.doesNotMatch(script, /<\/script/i);
});
