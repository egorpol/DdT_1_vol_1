(() => {
  "use strict";

  const filters = {
    priority: ["Priority", item => item.priority],
    corrected: ["Corrected 102–103", item => item.in_corrected_work && item.priority],
    annotations: ["Annotations", item => item.has_target_annot],
    extra: ["Extra CV Flags", item => item.category === "cv_extra"],
    all: ["All", () => true],
    unreviewed: ["Unreviewed", (item, decisions) => !done(decisions[item.item_id])],
  };
  const statuses = new Set(["apply_fix", "keep_published", "apply_custom", "deferred"]);
  const accids = {keep: "Keep", none: "None", s: "♯", f: "♭", n: "♮"};
  const annotActions = {keep: "No action", delete: "Delete", rewrite: "Rewrite", keep_human: "Keep · human verified"};
  const nonTextInputTypes = new Set(["checkbox", "radio", "button", "submit"]);
  const isObject = value => Boolean(value && typeof value === "object" && !Array.isArray(value));
  const done = decision => Boolean(decision && decision.status !== "deferred");
  const filterItems = (items, filter, decisions) => items.filter(item => filters[filter][1](item, decisions));
  const timestamp = () => new Date().toISOString();
  const toMap = (rows, key) => new Map((rows || []).map(row => [row[key], row]));

  function proposedNoteEdits(item) {
    return (item.proposed_note_edits || []).map(edit => ({
      note_id: edit.note_id, pname: edit.proposed_pname, oct: edit.proposed_oct, accid_mode: "keep",
    }));
  }

  function buildNoteEdits(item, rows) {
    const notes = toMap(item.notes, "note_id");
    const seen = new Set();
    const edits = [];
    for (const row of rows) {
      const current = notes.get(row.note_id);
      const pname = String(row.pname).trim().toLowerCase();
      const oct = String(row.oct).trim();
      if (!current || seen.has(row.note_id) || !/^[a-g]$/.test(pname) || !/^[0-8]$/.test(oct)
          || !Object.hasOwn(accids, row.accid_mode)) {
        throw new Error(`Invalid or repeated note edit for ${row.note_id}.`);
      }
      seen.add(row.note_id);
      if (pname !== current.pname || Number(oct) !== current.oct || row.accid_mode !== "keep") {
        edits.push({note_id: row.note_id, pname, oct: Number(oct), accid_mode: row.accid_mode});
      }
    }
    return edits;
  }

  function suggestedAnnotations(item) {
    return (item.annotations || []).filter(annot => annot.suggested_action !== "keep").map(annot => ({
      annot_id: annot.annot_id, action: annot.suggested_action, text: annot.suggested_text || "",
    }));
  }

  function buildAnnotActions(item, rows) {
    const annotations = toMap(item.annotations, "annot_id");
    const seen = new Set();
    const actions = [];
    for (const row of rows) {
      if (!annotations.has(row.annot_id) || seen.has(row.annot_id) || !Object.hasOwn(annotActions, row.action)) {
        throw new Error(`Invalid or repeated annotation action for ${row.annot_id}.`);
      }
      seen.add(row.annot_id);
      if (row.action === "keep") continue;
      const text = String(row.text || "").trim();
      if (row.action === "rewrite" && !text) throw new Error("Enter the replacement annotation text.");
      actions.push({annot_id: row.annot_id, action: row.action, text});
    }
    return actions;
  }

  function buildDecision(item, status, draft = {}, decidedUtc = timestamp()) {
    if (!statuses.has(status)) throw new Error("Unknown decision status.");
    const proposed = status === "apply_fix";
    const editing = proposed || status === "apply_custom";
    const defaultNotes = proposedNoteEdits(item);
    const notes = editing ? buildNoteEdits(item, draft.note_edits ?? (proposed ? defaultNotes : [])) : [];
    const layers = proposed ? (item.proposed_layer_dsl || []) : editing ? (draft.custom_layer_dsl || []) : [];
    const measure = proposed ? (item.proposed_measure_dsl || null) : editing ? (draft.custom_measure_dsl || null) : null;
    const annots = status === "deferred" ? [] : buildAnnotActions(item,
      draft.annot_actions ?? (proposed ? suggestedAnnotations(item) : []));
    if (proposed) {
      const defaults = toMap(defaultNotes, "note_id");
      const changes = buildNoteEdits(item, defaultNotes);
      if (changes.some(edit => !notes.some(row => row.note_id === edit.note_id))
          || notes.some(edit => defaults.get(edit.note_id)?.pname !== edit.pname || defaults.get(edit.note_id)?.oct !== edit.oct)) {
        throw new Error("Choose Confirm Custom Edit for pitch changes outside the proposal.");
      }
    }
    if ((notes.length || layers.length || measure) && draft.accidentals_verified !== true) {
      throw new Error("Check Accidentals verified against the print before confirming a pitch or DSL edit.");
    }
    if (editing && !(notes.length || layers.length || measure || annots.length)) {
      throw new Error("Enter an edit, keep the published reading, or defer the bar.");
    }
    return {
      status, accidentals_verified: draft.accidentals_verified === true,
      optical_override: editing && draft.optical_override === true,
      note_edits: notes, custom_layer_dsl: layers, custom_measure_dsl: measure, annot_actions: annots,
      human_note: String(draft.human_note || "").trim(), decided_utc: decidedUtc,
    };
  }

  function applyDecision(decisions, itemId, decision) {
    return {...decisions, [itemId]: decision};
  }

  function exportDecisions(packet, decisions, updatedUtc = timestamp()) {
    return JSON.stringify({schema_version: 1, packet: packet.packet, updated_utc: updatedUtc, decisions}, null, 2) + "\n";
  }

  function importDecisions(packet, data) {
    const parsed = JSON.parse(data);
    if (!isObject(parsed) || parsed.schema_version !== 1 || parsed.packet !== packet.packet || !isObject(parsed.decisions)) {
      throw new Error("Choose a decisions.json export for this packet.");
    }
    const items = toMap(packet.items, "item_id");
    return Object.fromEntries(Object.entries(parsed.decisions).map(([id, decision]) => {
      if (!items.has(id) || !isObject(decision) || !statuses.has(decision.status) || !decision.decided_utc) {
        throw new Error(`Invalid decision for ${id}.`);
      }
      const current = packet.works?.[items.get(id).work_key]?.input_sha256;
      if (decision.input_sha256 && current && decision.input_sha256 !== current) {
        throw new Error(`The published input for ${id} changed. Verify this bar again.`);
      }
      const normalized = buildDecision(items.get(id), decision.status, decision, decision.decided_utc);
      if (decision.input_sha256) normalized.input_sha256 = decision.input_sha256;
      return [id, normalized];
    }));
  }

  function mergeDecisions(left, right) {
    const result = {...left};
    for (const [id, decision] of Object.entries(right)) {
      if (!Object.hasOwn(result, id) || decision.decided_utc >= result[id].decided_utc) result[id] = decision;
    }
    return result;
  }

  function shortcutBlocked(target) {
    if (target?.closest?.("textarea, select, [contenteditable=true]")) return true;
    const input = target?.closest?.("input");
    return Boolean(input && !nonTextInputTypes.has(input.type));
  }

  function scoreContext(item) {
    const signature = item.key_sig || {};
    const key = signature.by_staff
      ? Object.entries(signature.by_staff).map(([staff, entry]) => `St${staff} ${entry.sig ?? "—"}`).join(", ")
      : signature.sig ?? "—";
    const entering = item.active_clefs?.entering || {};
    const changes = item.active_clefs?.changes || {};
    const format = clef => `${clef.shape}${clef.line}${clef.dis ? ` (${clef.dis > 0 ? "+" : ""}${clef.dis})` : ""}`;
    const clefs = [...new Set([...Object.keys(entering), ...Object.keys(changes)])].map(staff => {
      const path = [entering[staff], ...(changes[staff] || [])].filter(Boolean).map(format);
      return `St${staff} ${path.filter((clef, index) => clef !== path[index - 1]).join(" → ")}`;
    });
    return `Key: ${key} · Clefs: ${clefs.join(", ") || "—"}`;
  }

  function statusBadges(item) {
    return [
      [item.priority, "PRIORITY"],
      [item.in_corrected_work, "CORRECTED WORK"],
      [item.has_target_annot && item.category !== "opus_107_m181", "FALSE ANNOT"],
      [item.cv_flagged, "CV FLAGGED"],
      [item.opus_claims?.some(claim => claim.raw_omr?.toLowerCase() === "right"), "RAW OMR RIGHT"],
    ].filter(([present]) => present).map(([, label]) => label);
  }

  globalThis.__VERIFICATION_PACKET_INTERNALS__ = {
    filterItems, buildNoteEdits, buildAnnotActions, buildDecision, applyDecision, exportDecisions, importDecisions, mergeDecisions,
    shortcutBlocked, scoreContext, statusBadges,
  };

  if (typeof document === "undefined") return;
  const $ = id => document.getElementById(id);
  const packet = JSON.parse($("packet-data").textContent);
  const endpoint = "/api/packet-state?packet=" + encodeURIComponent(packet.packet);
  const localKey = "ddt-band1-verification:" + packet.packet;
  const escape = value => String(value ?? "").replace(/[&<>"']/g, char => (
    {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char]
  ));
  const options = (values, chosen) => Object.entries(values).map(([value, name]) =>
    `<option value="${escape(value)}"${value === chosen ? " selected" : ""}>${escape(name)}</option>`).join("");
  const q = selector => [...$("item").querySelectorAll(selector)];
  let decisions = {};
  let filter = "priority";
  let activeId = null;
  let ruler = true;
  let systemOpen = false;
  let queue = Promise.resolve();
  let activeItem;
  const drafts = new Map();

  try {
    const local = localStorage.getItem(localKey);
    if (local) decisions = importDecisions(packet, local);
  } catch {
    $("storage-status").textContent = "Local decisions could not be loaded.";
  }

  function storeLocal() {
    try {
      localStorage.setItem(localKey, exportDecisions(packet, decisions));
      return true;
    } catch {
      return false;
    }
  }

  function save(id, decision) {
    const local = storeLocal();
    $("storage-status").textContent = "Saving…";
    queue = queue.then(async () => {
      try {
        if (location.protocol === "file:") throw new Error("Local file");
        const response = await fetch(endpoint, {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({item_id: id, decision})});
        if (!response.ok || !(await response.json()).ok) throw new Error("Server save failed");
        $("storage-status").textContent = "Saved to decisions.json";
      } catch {
        $("storage-status").textContent = local ? "Saved in this browser" : "Autosave unavailable. Download decisions.json.";
      }
    });
  }

  async function restoreServer() {
    if (location.protocol === "file:") return;
    try {
      const response = await fetch(endpoint);
      if (!response.ok) return;
      const state = await response.json();
      const serverDecisions = importDecisions(packet, exportDecisions(packet, state.decisions));
      const localDecisions = decisions;
      decisions = mergeDecisions(serverDecisions, localDecisions);
      storeLocal();
      for (const [id, decision] of Object.entries(localDecisions)) {
        if (!serverDecisions[id] || decision.decided_utc > serverDecisions[id].decided_utc) save(id, decision);
      }
      if (!activeItem || !drafts.has(activeId)) render();
      else refreshProgress();
    } catch {
      $("storage-status").textContent = "Server sync unavailable. Browser autosave is active.";
    }
  }

  function readDraft() {
    return {
      note_edits: q("tr[data-note]").map(row => {
        const pitch = row.querySelector("input").value.trim();
        return {note_id: row.dataset.note, pname: pitch[0] || "", oct: pitch.slice(1), accid_mode: row.querySelector("select").value};
      }),
      annot_actions: q("[data-annot]").map(row => ({
        annot_id: row.dataset.annot, action: row.querySelector("select").value, text: row.querySelector("textarea").value,
        explicit: row.dataset.explicit === "true",
      })),
      layer_text: $("layer-dsl").value, measure_text: $("measure-dsl").value, dsl_kind: $("dsl-kind").value,
      accidentals_verified: $("accidentals").checked, optical_override: $("optical").checked, human_note: $("human-note").value,
    };
  }

  function cachedDraft() {
    if (activeItem && $("accidentals")) drafts.set(activeItem.item_id, readDraft());
  }

  function readDsl(draft) {
    if (draft.dsl_kind === "layers") {
      const custom_layer_dsl = draft.layer_text.split("\n").filter(line => line.trim()).map(line => {
        const match = line.match(/^\s*s(\d+)\s+l(\d+)\s*[:=]\s*(.+)$/);
        if (!match) throw new Error("Enter one layer per line as s2 l1: DSL.");
        return {staff_n: match[1], layer_n: match[2], dsl: match[3].trim()};
      });
      if (!custom_layer_dsl.length) throw new Error("Enter at least one layer to replace.");
      return {custom_layer_dsl};
    }
    if (draft.dsl_kind === "measure") {
      const custom_measure_dsl = JSON.parse(draft.measure_text);
      if (!isObject(custom_measure_dsl) || !Object.keys(custom_measure_dsl).length) throw new Error("Enter staff/layer DSL as a JSON object.");
      return {custom_measure_dsl};
    }
    return {};
  }

  function record(status) {
    if (status === "apply_fix" && activeItem.category === "cv_extra") return;
    try {
      const draft = readDraft();
      if (status === "keep_published") draft.annot_actions = draft.annot_actions.filter(action => action.explicit);
      const dsl = status === "apply_custom" ? readDsl(draft) : {};
      const decision = buildDecision(activeItem, status, {...draft, ...dsl});
      const digest = packet.works?.[activeItem.work_key]?.input_sha256;
      if (digest) decision.input_sha256 = digest;
      const id = activeItem.item_id;
      const visible = filterItems(packet.items, filter, decisions);
      const index = visible.findIndex(item => item.item_id === id);
      decisions = applyDecision(decisions, id, decision);
      drafts.delete(id);
      save(id, decision);
      const remaining = filterItems(packet.items, filter, decisions);
      activeId = visible[index + 1]?.item_id || remaining.at(-1)?.item_id || id;
      render();
    } catch (error) {
      $("feedback").textContent = error.message;
    }
  }

  function refreshProgress() {
    for (const [key, [title]] of Object.entries(filters)) {
      const count = filterItems(packet.items, key, decisions).length;
      const button = $("filters").querySelector(`[data-filter="${key}"]`);
      button.textContent = `${title} (${count})`;
      button.setAttribute("aria-pressed", String(key === filter));
    }
    const reviewed = packet.items.filter(item => done(decisions[item.item_id])).length;
    const deferred = Object.values(decisions).filter(decision => decision.status === "deferred").length;
    $("progress").textContent = `${reviewed} of ${packet.items.length} reviewed · ${deferred} deferred`;
  }

  function showScan() {
    const paths = activeItem.assets;
    const scan = ruler ? paths.ruler_crop : paths.raw_crop;
    $("scan").src = scan;
    $("open-scan").href = scan;
    $("ruler").setAttribute("aria-pressed", String(ruler));
    $("scan-caption").textContent = ruler
      ? "Warped print staff lines. Left and right pitches follow the entering and exiting clefs. Red = encoded, green = CV best."
      : "Raw 1892 print crop. Use the full system to inspect the clef, signature, and adjacent bars.";
  }

  function render() {
    refreshProgress();
    const visible = filterItems(packet.items, filter, decisions);
    const item = visible.find(row => row.item_id === activeId) || visible[0];
    activeItem = item;
    activeId = item?.item_id ?? null;
    const index = visible.indexOf(item);
    $("prev").disabled = index <= 0;
    $("next").disabled = index < 0 || index >= visible.length - 1;
    if (!item) {
      $("item").innerHTML = "<p>No bars in this filter.</p>";
      return;
    }
    const draft = drafts.get(item.item_id);
    const saved = decisions[item.item_id];
    const savedWithEdits = saved?.status === "apply_fix" || saved?.status === "apply_custom";
    const cvOnly = item.category === "cv_extra";
    const proposed = cvOnly ? [] : proposedNoteEdits(item);
    const proposedIds = new Set(proposed.map(edit => edit.note_id));
    const edits = toMap(draft?.note_edits ?? (savedWithEdits ? saved.note_edits : proposed), "note_id");
    const annotations = toMap(draft?.annot_actions ?? (savedWithEdits ? saved.annot_actions : [
      ...suggestedAnnotations(item), ...(saved?.annot_actions || []),
    ]), "annot_id");
    const layers = savedWithEdits ? saved.custom_layer_dsl : item.proposed_layer_dsl;
    const measure = savedWithEdits ? saved.custom_measure_dsl : item.proposed_measure_dsl;
    const pitchRows = item.notes.map(note => {
      const edit = edits.get(note.note_id);
      const label = `Staff ${note.staff}, layer ${note.layer}, quarter ${note.onset_q}, ${note.note_id}`;
      const pitch = edit ? edit.pname + edit.oct : note.pname + note.oct;
      return `<tr data-note="${escape(note.note_id)}"${proposedIds.has(note.note_id) ? ' class="changed"' : ""}><td title="${escape(label)}">${note.staff}/${escape(note.layer)}</td><td>${note.onset_q}</td>
        <td>${escape(note.pname + note.oct)}${note.tied_in || note.tied_out ? " · tied" : ""}</td>
        <td>${escape(accids[note.written_accid] || note.written_accid || "–")}</td>
        <td><input class="pitch" aria-label="Pitch, ${escape(label)}" value="${escape(pitch)}" maxlength="2"></td>
        <td><select aria-label="Written accidental, ${escape(label)}">${options(accids, edit?.accid_mode || "keep")}</select></td></tr>`;
    }).join("");
    const annotationRows = item.annotations.map(annot => {
      const action = annotations.get(annot.annot_id);
      return `<div data-annot="${escape(annot.annot_id)}" data-explicit="${Boolean(action?.explicit || saved?.annot_actions?.some(row => row.annot_id === annot.annot_id))}">
        <p><strong>${escape(annot.label || annot.annot_id)}</strong> · ${escape(annot.annot_id)}</p><p>${escape(annot.text)}</p>
        <label class="field">Action <select>${options(annotActions, action?.action || "keep")}</select></label>
        <textarea aria-label="Replacement annotation text" ${action?.action !== "rewrite" ? "hidden" : ""}>${escape(action?.text || annot.text)}</textarea></div>`;
    }).join("");
    const menu = visible.map(row => `<option value="${escape(row.item_id)}" ${row === item ? "selected" : ""}>${escape(row.catalogue)} · m. ${escape(row.measure_n)}</option>`).join("");
    $("item").innerHTML = `
      <div class="toolbar"><label>Bar <select id="jump">${menu}</select></label>
      <span>Print p. ${escape(item.printed_page)} · System ${escape(item.system_index)} · ${index + 1}/${visible.length}</span></div>
      <h2>${escape(item.catalogue)} · m. ${escape(item.measure_n)}</h2><p>${escape(item.work_title)}</p>
      <p>${escape(scoreContext(item))}</p>
      <div class="badges">${statusBadges(item).map(label => `<span>${escape(label)}</span>`).join("")}</div>
      <div class="layout"><section class="panel"><h3>1892 print</h3>
      <button id="ruler" type="button">Staff ruler · R</button>
      <figure><a id="open-scan" target="_blank" rel="noopener" aria-label="Open full-size print crop">
      <img id="scan" alt="1892 print measure crop"></a><figcaption id="scan-caption"></figcaption></figure>
      <details id="system" ${systemOpen ? "open" : ""}><summary>Full system strip · S</summary>
      <a href="${escape(item.assets.system_strip)}" target="_blank" rel="noopener"><img loading="lazy" src="${escape(item.assets.system_strip)}" alt="Full 1892 print system"></a></details>
      <h3>Published score</h3><img src="${escape(item.assets.verovio_svg)}" alt="Published Verovio system with the active bar highlighted">
      <details open><summary>Opus and CV evidence</summary>
      ${cvOnly ? "<p>Use CV scores as a guide. Verify any pitch and accidental on the print before entering a custom edit.</p>" : ""}
      <p>Minimum CV score ${escape(item.cv_result.min_score ?? "unavailable")}</p>
      <pre>${escape(JSON.stringify({opus: item.opus_claims, flagged_notes: item.cv_result.flagged_notes}, null, 2))}</pre></details>
      </section><section class="panel"><h3>Editorial decision</h3>
      <div class="notice"><label><input id="accidentals" type="checkbox" ${(draft?.accidentals_verified ?? saved?.accidentals_verified) ? "checked" : ""}>
      Accidentals verified against the print</label><p>Check each sharp, flat, and natural before confirming a pitch or DSL edit. A pitch proposal keeps the published written accidental by default.</p></div>
      <div class="scroll"><table><thead><tr><th>Staff/layer</th><th>Quarter</th><th>Published</th><th>Written</th><th>Pitch</th><th>Accidental</th></tr></thead><tbody>${pitchRows}</tbody></table></div>
      <details ${(draft?.dsl_kind && draft.dsl_kind !== "none") || measure || layers?.length ? "open" : ""}><summary>Custom layer or measure DSL</summary>
      <pre>${escape(JSON.stringify(item.current_dsl, null, 2))}</pre>
      <label class="field">Replace <select id="dsl-kind">${options({none: "Neither", layers: "Layers", measure: "Whole measure"},
          draft?.dsl_kind ?? (measure ? "measure" : layers?.length ? "layers" : "none"))}</select></label>
      <label id="layer-field" class="field">One layer per line (s2 l1: DSL)
      <textarea class="dsl" id="layer-dsl">${escape(draft?.layer_text ?? (layers || []).map(layer => `s${layer.staff_n} l${layer.layer_n}: ${layer.dsl}`).join("\n"))}</textarea></label>
      <label id="measure-field" class="field">Staff/layer DSL object
      <textarea class="dsl" id="measure-dsl">${escape(draft?.measure_text ?? JSON.stringify(measure || item.editable_dsl, null, 2))}</textarea></label></details>
      ${annotationRows ? "<h3>Annotations</h3>" + annotationRows : ""}
      <label class="field"><input id="optical" type="checkbox" ${(draft?.optical_override ?? saved?.optical_override) ? "checked" : ""}> Accept my print reading if the optical gate holds this bar</label>
      <label class="field">Human note <textarea id="human-note">${escape(draft?.human_note ?? saved?.human_note ?? "")}</textarea></label>
      <div class="actions">
      <button class="primary" data-status="apply_fix"${cvOnly ? " disabled" : ""}>1 · Confirm Proposed Fix</button>
      <button data-status="keep_published">2 · Keep Published (False Alarm)</button>
      <button data-status="apply_custom">3 · Confirm Custom Edit</button>
      <button data-status="deferred">4 · Defer</button></div>
      <p id="feedback" role="alert"></p>${saved ? `<p>Saved decision: ${escape(saved.status.replaceAll("_", " "))}</p>` : ""}</section></div>`;
    showScan();
    $("jump").onchange = event => {
      cachedDraft();
      activeId = event.target.value;
      render();
    };
    $("ruler").onclick = () => { ruler = !ruler; showScan(); };
    $("system").ontoggle = event => { systemOpen = event.target.open; };
    const showDsl = () => {
      $("layer-field").style.display = $("dsl-kind").value === "layers" ? "" : "none";
      $("measure-field").style.display = $("dsl-kind").value === "measure" ? "" : "none";
    };
    $("dsl-kind").onchange = showDsl;
    showDsl();
    for (const row of q("[data-annot]")) {
      row.querySelector("select").onchange = event => {
        row.dataset.explicit = "true";
        row.querySelector("textarea").hidden = event.target.value !== "rewrite";
      };
    }
    for (const button of q("[data-status]")) button.onclick = () => record(button.dataset.status);
    $("item").oninput = cachedDraft;
  }

  function move(delta) {
    const visible = filterItems(packet.items, filter, decisions);
    const next = visible[visible.findIndex(item => item.item_id === activeId) + delta];
    if (next) {
      cachedDraft();
      activeId = next.item_id;
      render();
    }
  }

  $("filters").innerHTML = Object.keys(filters).map(key => `<button data-filter="${key}"></button>`).join("");
  for (const button of $("filters").querySelectorAll("button")) {
    button.onclick = () => { cachedDraft(); filter = button.dataset.filter; render(); };
  }
  $("prev").onclick = () => move(-1);
  $("next").onclick = () => move(1);
  $("download").onclick = () => {
    const url = URL.createObjectURL(new Blob([exportDecisions(packet, decisions)], {type: "application/json"}));
    const a = document.createElement("a");
    a.href = url;
    a.download = "decisions.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  $("import").onclick = () => $("import-file").click();
  $("import-file").onchange = async event => {
    try {
      const incoming = importDecisions(packet, await event.target.files[0].text());
      const previous = decisions;
      decisions = mergeDecisions(decisions, incoming);
      for (const [id, decision] of Object.entries(decisions)) {
        if (decision !== previous[id]) {
          drafts.delete(id);
          save(id, decision);
        }
      }
      render();
    } catch (error) {
      $("storage-status").textContent = error.message;
    } finally {
      event.target.value = "";
    }
  };

  document.addEventListener("keydown", event => {
    if (!activeItem || event.altKey || event.metaKey || event.ctrlKey || event.repeat
        || shortcutBlocked(event.target)) return;
    const key = event.key.toLowerCase();
    const status = {1: "apply_fix", 2: "keep_published", 3: "apply_custom", 4: "deferred"}[key];
    if (status) record(status);
    else if (key === "j") move(1);
    else if (key === "k") move(-1);
    else if (key === "r") $("ruler").click();
    else if (key === "s") $("system").open = !$("system").open;
    else return;
    event.preventDefault();
  });
  render();
  restoreServer();
})();
