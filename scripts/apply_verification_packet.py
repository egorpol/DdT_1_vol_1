#!/usr/bin/env python3
"""Apply human-confirmed Band 1 verification decisions as recorded MEI operations."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__" and "--dry-run" in sys.argv:
    sys.dont_write_bytecode = True

from lxml import etree

from ai_editorial_loop import patch_ops
from ai_editorial_loop.dsl import MEI, XML_ID
from review_server import load_json

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from validation.rules import unverified_print_claims

REOPEN = {"part1_01_wir_glaeuben_all", "part1_02_io_son_ferito"}
REOPEN_103 = "part1_02_io_son_ferito"
REOPENED_STATUS = "ai-audited-pending-human-review"
REOPENED_NOTE = ("Reopened after the Band 1 optical audit identified pitch positions requiring "
                 "new verification against the 1892 print.")
STATUSES = {"apply_fix", "apply_custom", "keep_published", "deferred"}
ACCIDENTALS = {"keep", "none", "s", "f", "n"}


class PacketApplyError(ValueError):
    """The packet or its decisions could not be applied safely."""


def _read_json(path):
    return load_json(path.read_text(encoding="utf-8"))


def _json_bytes(data):
    return (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _list(value, name):
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise PacketApplyError(f"{name} must be a list of objects")
    return value


def _number(value):
    return str(value) if type(value) in (str, int) else ""


def _layer_key(edit):
    staff, layer = (_number(edit.get(key)) for key in ("staff_n", "layer_n"))
    if not re.fullmatch(r"[1-9]\d*", staff) or not re.fullmatch(r"[1-9]\d*", layer):
        raise PacketApplyError(f"Invalid staff or layer number: {staff!r}, {layer!r}")
    return staff, layer


def _written(note):
    return note.get("accid") or next((a.get("accid") for a in note.findall(f"{MEI}accid") if a.get("accid")), None)


def _default_notes(item):
    return [{"note_id": e["note_id"], "pname": e["proposed_pname"], "oct": e["proposed_oct"], "accid_mode": "keep"}
            for e in item.get("proposed_note_edits", [])]


def _default_annotations(item):
    return [{"annot_id": a["annot_id"], "action": a["suggested_action"], "text": a.get("suggested_text", "")}
            for a in item.get("annotations", []) if a.get("suggested_action") in {"delete", "rewrite"}]


def _compile_item(item, decision, measure):
    status = decision["status"]
    mid = item["measure_id"]
    ops = []
    editing = status in {"apply_fix", "apply_custom"}
    proposal = status == "apply_fix"
    defaults = _default_notes(item) if proposal else []
    edits = _list(decision.get("note_edits", defaults), "note_edits")
    if proposal and not edits:
        edits = defaults
    layers = _list(item.get("proposed_layer_dsl", []) if proposal else decision.get("custom_layer_dsl", []),
                   "layer DSL")
    measure_dsl = item.get("proposed_measure_dsl") if proposal else decision.get("custom_measure_dsl")
    if not editing and (edits or layers or measure_dsl is not None):
        raise PacketApplyError(f"{status} cannot apply pitch or DSL edits")
    if (edits or layers or measure_dsl is not None) and decision.get("accidentals_verified") is not True:
        raise PacketApplyError("Pitch and DSL edits require accidentals_verified=true")
    if type(decision.get("optical_override", False)) is not bool:
        raise PacketApplyError("optical_override must be a boolean")
    if measure_dsl is not None:
        if edits or layers:
            raise PacketApplyError("A whole-measure DSL replacement cannot be combined with note or layer edits")
        if not isinstance(measure_dsl, dict) or not measure_dsl:
            raise PacketApplyError("Measure DSL must contain at least one staff")
        for staff, values in measure_dsl.items():
            _layer_key({"staff_n": staff, "layer_n": "1"})
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() for v in values):
                raise PacketApplyError("Measure DSL values must be non-empty layer strings")
        ops.append({"op": "replace_measure_dsl", "measure_id": mid, "staff_dsl": measure_dsl})

    replaced = set()
    for spec in layers:
        staff, layer = _layer_key(spec)
        dsl = spec.get("dsl")
        if (staff, layer) in replaced or not isinstance(dsl, str) or not dsl.strip():
            raise PacketApplyError(f"Missing or repeated DSL for staff {staff} layer {layer}")
        replaced.add((staff, layer))
        ops.append({"op": "replace_layer_dsl", "measure_id": mid, "staff_n": staff, "layer_n": layer, "dsl": dsl})

    live_notes = {n.get(XML_ID): (n, (s.get("n"), layer.get("n", "1")))
                  for s in measure.findall(f"{MEI}staff") for layer in s.findall(f"{MEI}layer")
                  for n in layer.iter(f"{MEI}note")}
    proposed = {e["note_id"]: (e["pname"], str(e["oct"])) for e in defaults}
    seen = set()
    for edit in edits:
        nid = edit.get("note_id")
        if not isinstance(nid, str) or nid not in live_notes or nid in seen:
            raise PacketApplyError(f"Unknown or repeated note in measure {mid}: {nid!r}")
        seen.add(nid)
        note, layer = live_notes[nid]
        if layer in replaced:
            raise PacketApplyError(f"{nid}: note edit overlaps a layer replacement")
        pname, oct_val = edit.get("pname"), _number(edit.get("oct"))
        if not isinstance(pname, str) or not re.fullmatch(r"[a-g]", pname) or not re.fullmatch(r"[0-8]", oct_val):
            raise PacketApplyError(f"{nid}: invalid pitch {pname!r}{oct_val}")
        if proposal and proposed.get(nid) != (pname, oct_val):
            raise PacketApplyError(f"{nid}: use apply_custom for a pitch outside the proposal")
        if (note.get("pname"), note.get("oct")) != (pname, oct_val):
            ops.append({"op": "set_pitch", "note_id": nid, "pname": pname, "oct": int(oct_val)})
        mode = edit.get("accid_mode", "keep")
        if not isinstance(mode, str) or mode not in ACCIDENTALS:
            raise PacketApplyError(f"{nid}: invalid accid_mode {mode!r}")
        if mode != "keep":
            accidental = None if mode == "none" else mode
            if _written(note) != accidental:
                ops.append({"op": "set_accid", "note_id": nid, "accid": accidental})
    if proposal and seen != proposed.keys():
        raise PacketApplyError("Confirm all proposed pitches together or use apply_custom")

    annotations = {a.get(XML_ID) for a in measure.iter(f"{MEI}annot")}
    actions = _list(decision.get("annot_actions", _default_annotations(item) if proposal else []), "annot_actions")
    seen.clear()
    for action in actions:
        aid = action.get("annot_id")
        if not isinstance(aid, str) or aid not in annotations or aid in seen:
            raise PacketApplyError(f"Unknown or repeated annotation in measure {mid}: {aid!r}")
        seen.add(aid)
        kind = action.get("action")
        if kind == "delete":
            ops.append({"op": "remove_editorial_annot", "annot_id": aid})
        elif kind == "rewrite":
            replacement = action.get("text")
            if not isinstance(replacement, str) or not replacement.strip():
                raise PacketApplyError(f"{aid}: annotation rewrite requires replacement text")
            ops.append({"op": "update_editorial_annot", "annot_id": aid,
                        "text": replacement.strip(), "resp": "#resp.editor"})
        elif kind in ("keep_human", "keep_human_verified"):
            ops.append({"op": "update_editorial_annot", "annot_id": aid, "resp": "#resp.editor"})
        else:
            raise PacketApplyError(f"{aid}: invalid annotation action {kind!r}")
    if editing and not ops:
        raise PacketApplyError(f"{status} did not confirm any changes")
    return ops


def tie_pitch_issues(root):
    notes = {n.get(XML_ID): (n.get("pname"), n.get("oct")) for n in root.iter(f"{MEI}note") if n.get(XML_ID)}
    issues = []
    for tie in root.iter(f"{MEI}tie"):
        start, end = (tie.get(key, "").removeprefix("#") for key in ("startid", "endid"))
        if start in notes and end in notes and notes[start] != notes[end]:
            issues.append(f"Tie pitch mismatch: {start} ({''.join(p or '?' for p in notes[start])})"
                          f" -> {end} ({''.join(p or '?' for p in notes[end])})")
    return issues


def _dropped_cross_bar_ties(before, after, ops):
    measures = {op["measure_id"] for op in ops if op["op"] == "replace_measure_dsl"}
    layers = {(op["measure_id"], op["staff_n"], op["layer_n"]) for op in ops if op["op"] == "replace_layer_dsl"}
    if not (measures or layers):
        return []

    def cross_bar_edges(root):
        notes = {note.get(XML_ID): (measure.get(XML_ID), staff.get("n"), layer.get("n", "1"),
                                   note.get("pname"), note.get("oct"))
                 for measure in root.iter(f"{MEI}measure") for staff in measure.findall(f"{MEI}staff")
                 for layer in staff.findall(f"{MEI}layer") for note in layer.iter(f"{MEI}note") if note.get(XML_ID)}

        def endpoint_key(note_id, note):
            # DSL compilation can regenerate a tied note's ID. Preserve the
            # voice and pitch at rekeyed endpoints and exact IDs elsewhere.
            return note if note[0] in measures or note[:3] in layers else note_id

        edges = {}
        for tie in root.iter(f"{MEI}tie"):
            start, end = (tie.get(attr, "").removeprefix("#") for attr in ("startid", "endid"))
            a, b = notes.get(start), notes.get(end)
            if a is not None and b is not None and a[0] != b[0]:
                key = (endpoint_key(start, a), endpoint_key(end, b))
                if key != (start, end):
                    edges[start, end] = key
        return edges

    old, new = cross_bar_edges(before), cross_bar_edges(after)
    remaining = Counter(new[pair] for pair in new.keys() - old.keys())
    issues = []
    for start, end in sorted(old.keys() - new.keys()):
        key = old[start, end]
        if remaining[key]:
            remaining[key] -= 1
        else:
            issues.append(f"Dropped cross-bar tie: {start} -> {end}")
    return issues


def _verify_mei(raw, schema):
    issues = tie_pitch_issues(ET.fromstring(raw))
    node = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    schema_issues = [] if schema.validate(node) else [entry.message for entry in schema.error_log]
    return issues, schema_issues


def _reopen_header(root, date):
    revision = root.find(f"{MEI}meiHead/{MEI}revisionDesc")
    if revision is None:
        raise PacketApplyError("SSWV 103 is missing revisionDesc")
    for paragraph in revision.iter(f"{MEI}p"):
        if paragraph.text and "0 issues, 0 XML edits" in paragraph.text:
            paragraph.text = paragraph.text.replace(", 0 issues, 0 XML edits", "")
    if not any(paragraph.text == REOPENED_NOTE for paragraph in revision.iter(f"{MEI}p")):
        change = ET.SubElement(revision, f"{MEI}change", {"isodate": date, "resp": "#resp.editor"})
        ET.SubElement(ET.SubElement(change, f"{MEI}changeDesc"), f"{MEI}p").text = REOPENED_NOTE


def _reopen_manifests(root, manifest):
    outputs = {}
    for filename, data in (("works.json", manifest), ("editorial-works.json", _read_json(root / "validation/editorial-works.json"))):
        found = set()
        for work in data["works"]:
            if work["key"] in REOPEN:
                found.add(work["key"])
                work["editorial_status"] = REOPENED_STATUS
                work.pop("review", None)
                work.pop("page_reviews", None)
                work["reopened_note"] = REOPENED_NOTE
        if found != REOPEN:
            raise PacketApplyError(f"{filename}: missing SSWV 102 or 103")
        scope = data["scope"].replace("SSWV 102–103 pp. 5–15, SSWV 108", "SSWV 108")
        scope = scope.replace("SSWV 104–107, 111–114", "SSWV 102–107, 111–114")
        scope = re.sub(r"(?<=133–158 pp\. )16–50", "5–50", scope)
        data["scope"] = scope
        outputs[root / "validation" / filename] = _json_bytes(data)
    path = root / "README.md"
    readme = path.read_text(encoding="utf-8").replace("`SSWV 102–103`, `SSWV 108–110`", "`SSWV 108–110`")
    readme = readme.replace("`SSWV 104`–`107`", "`SSWV 102`–`107`", 1)
    for key in sorted(REOPEN):
        readme = re.sub(rf"(^\|[^\n]*`{re.escape(key)}`\s*\|\s*)`corrected`",
                        rf"\1`{REOPENED_STATUS}`", readme, flags=re.M)
    outputs[path] = readme.encode()
    return outputs


CHANGELOG_CLAIMS = {
    "annot_p143_m31_clef_slip": ("part2_11_allemande_also_gehts_corr.mei",
        ", diplomatic `encoding-note` on p. 143 m. 31 / global m. 76 for the 1892 1-bar-early F4-clef-position engraving slip in Staff 2 Layer 1"),
    "annot_p146_m16_dot": ("part2_11_allemande_also_gehts_corr.mei",
        ", `encoding-note` on p. 146 m. 16 / global m. 163 omitted dot on unison `g4:2.`"),
    "annot_p178_m35_octave": ("part3_07_magnificat_6_toni_corr.mei",
        ", with `encoding-note` `annot_p178_m35_octave` on p. 178 Sys 7 m. 1 / global m. 35 Staff 2 Layer 1 beat 4 engraved an octave low as `a2`"),
    "annot_p186_m4_third_low": ("part3_09_magnificat_8_toni_corr.mei",
        ", with `encoding-note` `annot_p186_m4_third_low` on p. 186 Sys 1 m. 4 / local m. 4 / global m. 74 Staff 2 Layer 1 beats 1–3 engraved a third low as `a2–b2–c3`"),
}
CHANGELOG_BULLET = ("- Recorded human verification against the 1892 print for Band 1 and withdrew "
                    "the resolved print-error claims.\n")


def _changelog_update(raw, resolved):
    lines = raw.decode().splitlines(keepends=True)
    by_file = defaultdict(list)
    for aid, (filename, claim) in CHANGELOG_CLAIMS.items():
        if aid in resolved:
            by_file[filename].append(claim)
    for filename, claims in by_file.items():
        for index, line in enumerate(lines):
            if f"`{filename}`" not in line:
                continue
            count = sum(claim in line for claim in claims)
            if count:
                for claim in claims:
                    line = line.replace(claim, "")
                def annotation_count(match):
                    remaining = int(match[1]) - count
                    noun = "annotation" if remaining == 1 else "annotations"
                    return f"`{remaining}` `encoding-note` {noun}"

                line = re.sub(r"`(\d+)` `encoding-note` annotations?", annotation_count, line)
                lines[index] = line
            break
    text = "".join(lines)
    if resolved and CHANGELOG_BULLET not in text:
        heading = "### Fixed\n\n" if "### Fixed\n\n" in text else "### Changed\n\n"
        if heading not in text:
            raise PacketApplyError("CHANGELOG.md is missing a Fixed or Changed heading")
        text = text.replace(heading, heading + CHANGELOG_BULLET, 1)
    return text.encode()


def _replace_bytes(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temp = Path(handle.name)
            if path.exists():
                os.fchmod(handle.fileno(), stat.S_IMODE(path.stat().st_mode))
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _publish(outputs, originals):
    for path in outputs:
        current = path.read_bytes() if path.exists() else None
        if current != originals[path]:
            raise PacketApplyError(f"File changed during remediation: {path}")
    applied = []
    try:
        for path, data in outputs.items():
            if data != originals[path]:
                _replace_bytes(path, data)
                applied.append(path)
    except OSError:
        for path in reversed(applied):
            if originals[path] is None:
                path.unlink()
            else:
                _replace_bytes(path, originals[path])
        raise


def _selected(packet, decisions, works):
    if (packet.get("schema_version") != 1 or decisions.get("schema_version") != 1
            or not isinstance(packet.get("packet"), str) or packet["packet"] != decisions.get("packet")
            or not isinstance(decisions.get("decisions"), dict)):
        raise PacketApplyError("Packet and decisions must share a schema_version 1 packet name")
    items = _list(packet.get("items"), "items")
    ids = {item["item_id"] for item in items}
    if len(ids) != len(items) or decisions["decisions"].keys() - ids:
        raise PacketApplyError("Packet item IDs must be unique and every decision must name a packet item")
    by_work = defaultdict(list)
    measures = set()
    for item in items:
        decision = decisions["decisions"].get(item["item_id"])
        if decision is None:
            continue
        if not isinstance(decision, dict) or decision.get("status") not in STATUSES:
            raise PacketApplyError(f"{item['item_id']}: invalid human decision")
        if decision["status"] == "deferred":
            continue
        key = item["work_key"]
        if key not in works or works[key]["file"] != item["mei_file"]:
            raise PacketApplyError(f"{item['item_id']}: MEI path disagrees with work manifest")
        identity = (key, item["measure_id"])
        if identity in measures:
            raise PacketApplyError(f"{item['item_id']}: multiple decisions target the same measure")
        measures.add(identity)
        by_work[key].append((item, decision))
    return by_work


def _position_record(item, decision, ops):
    if any(op["op"] != "update_editorial_annot" or "text" in op for op in ops):
        status = "corrected"
    elif ops:
        status = "verified_print"
    else:
        status = "dismissed_false_alarm"
    return {"unit_id": item["bsb_stem"], "work_key": item["work_key"], "measure_id": item["measure_id"],
            "item_id": item["item_id"], "decision": status, "decided_utc": decision.get("decided_utc"),
            "human_note": decision.get("human_note", ""), "accidentals_verified": decision.get("accidentals_verified") is True,
            "optical_override": decision.get("optical_override") is True}


def apply_packet(packet_path, decisions_path, *, root=ROOT, ledger=None, position_decisions=None,
                 dry_run=False, allow_optical_override=False, reopen_102_103=False,
                 update_changelog=False, strict_print_guard=False):
    """Validate all work candidates before replacing any published files."""
    root = root.resolve()
    ledger = (ledger or root / "validation/remediation/band1_a2_ops.json").resolve()
    position_decisions = (position_decisions or root / "validation/remediation/band1_position_decisions.json").resolve()

    # A directory lock coordinates concurrent appliers without creating a lock
    # file. The dry run uses a shared lock and performs no filesystem writes.
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        packet_raw = packet_path.read_bytes()
        packet, decisions = load_json(packet_raw.decode()), _read_json(decisions_path)
        manifest_path = root / "validation/works.json"
        manifest = _read_json(manifest_path)
        works = {w["key"]: w for w in manifest["works"]}
        by_work = _selected(packet, decisions, works)
        profile_path = root / "validation/profile.json"
        profile = _read_json(profile_path)
        schema = etree.RelaxNG(etree.parse(str(root / profile["schema"])))
        protected = {packet_path.resolve(), decisions_path.resolve(), manifest_path, profile_path,
                     root / "validation/editorial-works.json", root / "validation/editorial-reports.json",
                     root / "validation/kritische_bemerkungen.json", root / "README.md", root / "CHANGELOG.md",
                     root / "HANDOFF.md", *((root / work["file"]).resolve() for work in works.values())}
        if ledger == position_decisions or any(path in protected or path.suffix != ".json" for path in (ledger, position_decisions)):
            raise PacketApplyError("Ledger and position decisions must use distinct JSON paths outside the source files")
        return _apply_locked(root, packet_path, decisions_path, packet, manifest, by_work, profile,
                             schema, ledger, position_decisions, now, _sha(packet_raw), dry_run=dry_run,
                             allow_optical_override=allow_optical_override, reopen=reopen_102_103,
                             update_changelog=update_changelog, strict_print_guard=strict_print_guard)
    finally:
        os.close(descriptor)


def _apply_locked(root, packet_path, decisions_path, packet, manifest, by_work, profile,
                  schema, ledger, position_decisions, now, packet_digest, *, dry_run, allow_optical_override,
                  reopen, update_changelog, strict_print_guard):
    existing = _read_json(ledger) if ledger.exists() else {"works": []}
    prior_works = {work["work_key"]: work for work in existing["works"]}
    prior_positions = _read_json(position_decisions) if position_decisions.exists() else {"decisions": []}
    position_entries = prior_positions.get("decisions", []) if isinstance(prior_positions, dict) else prior_positions
    position_records = {(d.get("unit_id") or d.get("stem"), d.get("measure_id")): d for d in position_entries}
    originals, outputs, work_rows, jobs, errors = {}, {}, [], [], []
    resolved_claims = set()
    for work in manifest["works"]:
        key = work["key"]
        if key not in by_work and not (reopen and key == REOPEN_103):
            continue
        path = (root / work["file"]).resolve()
        row = {"work_key": key, "mei_file": work["file"], "ops": [], "decisions_applied": {},
               "tie_issues": [], "schema_issues": []}
        work_rows.append(row)
        try:
            if not path.is_relative_to(root) or path.suffix != ".mei":
                raise PacketApplyError("Manifest path must point to a local MEI file")
            raw = originals[path] = path.read_bytes()
            row["sha256_before"] = _sha(raw)
            expected = packet.get("works", {}).get(key, {}).get("input_sha256")
            prior = prior_works.get(key, {})
            same_packet = prior.get("packet_sha256") == packet_digest and prior.get("sha256_after") == row["sha256_before"]
            if expected and expected != row["sha256_before"] and not same_packet:
                raise PacketApplyError("Published MEI changed after the packet was built. Rebuild and reverify the work.")
            mei = ET.fromstring(raw)
            measurements = {m.get(XML_ID): m for m in mei.iter(f"{MEI}measure")}
            overrides = set()
            for item, decision in by_work.get(key, []):
                iid, mid = item["item_id"], item["measure_id"]
                if decision.get("input_sha256") and decision["input_sha256"] != expected:
                    raise PacketApplyError(f"{iid}: the decision was recorded against a different packet input")
                decision = {**decision, "accidentals_verified": decision.get("accidentals_verified") is True}
                previous = prior.get("packet_decisions", prior.get("decisions_applied", {})).get(iid) if same_packet else None
                if previous is not None:
                    if previous != decision:
                        raise PacketApplyError(f"{iid}: prior decision differs. Rebuild a packet for the current MEI.")
                    continue
                try:
                    if mid not in measurements or measurements[mid].get("n") != str(item["measure_n"]):
                        raise PacketApplyError(f"Measure {mid!r} does not match the packet")
                    typed_ops = _compile_item(item, decision, measurements[mid])
                except PacketApplyError as exc:
                    raise PacketApplyError(f"{iid}: {exc}") from exc
                row["ops"].extend(typed_ops)
                row["decisions_applied"][iid] = decision
                if decision.get("optical_override") is True:
                    overrides.add(mid)
                position = _position_record(item, decision, typed_ops)
                position_records[position["unit_id"], mid] = position
                resolved_claims.update(op["annot_id"] for op in typed_ops if op["op"] == "remove_editorial_annot")
            reopen_header = reopen and key == REOPEN_103
            try:
                changed, _ = patch_ops.apply_patch_ops(mei, row["ops"])
            except patch_ops.PatchError:
                try:
                    unfiltered, _ = patch_ops.apply_patch_ops(mei, row["ops"], enforce_conservation=False)
                except patch_ops.PatchError:
                    unfiltered = None
                if unfiltered is not None:
                    row["tie_issues"] = tie_pitch_issues(unfiltered) + _dropped_cross_bar_ties(mei, unfiltered, row["ops"])
                    if row["tie_issues"]:
                        raise PacketApplyError("; ".join(row["tie_issues"]))
                raise
            row["tie_issues"] = tie_pitch_issues(changed) + _dropped_cross_bar_ties(mei, changed, row["ops"])
            if row["tie_issues"]:
                raise PacketApplyError("; ".join(row["tie_issues"]))
            if row["ops"]:
                jobs.append((path, row, overrides, reopen_header))
            elif reopen_header:
                _reopen_header(changed, now[:10])
                from camat.check_mei_consistency import strip_ppq_text
                xml, _ = strip_ppq_text(patch_ops.serialize_mei_with_pis(changed, original_text=raw.decode()))
                candidate = xml.encode()
                row["tie_issues"], row["schema_issues"] = _verify_mei(candidate, schema)
                if row["tie_issues"] or row["schema_issues"]:
                    raise PacketApplyError("; ".join(row["tie_issues"] + row["schema_issues"]))
                outputs[path] = candidate
            row["sha256_after"] = _sha(outputs.get(path, raw))
        except (ValueError, KeyError, TypeError, OSError, ET.ParseError) as exc:
            errors.append(f"{key}: {exc}")

    summary = {"ok": False, "dry_run": dry_run, "works": work_rows, "errors": errors,
               "ops": sum(len(row["ops"]) for row in work_rows),
               "annotations": sum(op["op"].endswith("editorial_annot") for row in work_rows for op in row["ops"])}
    if errors:
        return summary

    if jobs:
        with tempfile.TemporaryDirectory(prefix="band1-a2-") as directory:
            for index, (path, row, overrides, reopen_header) in enumerate(jobs):
                source = Path(directory) / f"{index}-input.mei"
                staged = Path(directory) / f"{index}-{path.name}"
                try:
                    source.write_bytes(originals[path])
                    result = patch_ops.apply_patch_file(
                        source, row["ops"], mei_out=staged, strip_ppq=True, regen_accid_ges=True,
                        position_gate=not allow_optical_override, position_source="band1_a2_verification",
                        position_override_measure_ids=overrides,
                        position_holds_path=staged.with_suffix(".holds.json"),
                    )
                    gate = result.get("position_gate", {})
                    if gate:
                        row["position_gate"] = {k: v for k, v in gate.items() if k != "holds_file"}
                    if gate.get("held_measure_ids"):
                        held = ", ".join(gate["held_measure_ids"])
                        raise PacketApplyError(f"Optical gate held {held}. An explicit per-bar override is required.")
                    candidate = staged.read_bytes()
                    if reopen_header:
                        mei = ET.fromstring(candidate)
                        _reopen_header(mei, now[:10])
                        candidate = patch_ops.serialize_mei_with_pis(mei, original_text=candidate.decode()).encode()
                    row["tie_issues"], row["schema_issues"] = _verify_mei(candidate, schema)
                    if row["tie_issues"] or row["schema_issues"]:
                        raise PacketApplyError("; ".join(row["tie_issues"] + row["schema_issues"]))
                    outputs[path] = candidate
                    row["sha256_after"] = _sha(candidate)
                except (ValueError, OSError, ET.ParseError) as exc:
                    errors.append(f"{row['work_key']}: {exc}")
        if errors:
            return summary

    if strict_print_guard:
        unresolved = []
        for work in manifest["works"]:
            path = (root / work["file"]).resolve()
            raw = outputs[path] if path in outputs else path.read_bytes()
            unresolved.extend(f"{work['key']}:{a.get(XML_ID)}" for a in unverified_print_claims(ET.fromstring(raw), work, _sha(raw)))
        if unresolved:
            errors.append("Unverified print claims remain: " + ", ".join(unresolved))
            return summary
        profile["reject_unverified_print_claims_on_review"] = True
        outputs[root / "validation/profile.json"] = _json_bytes(profile)
    if reopen:
        outputs.update(_reopen_manifests(root, manifest))
    if update_changelog:
        # A previous invocation may have applied the corresponding annotation
        # operations without requesting the changelog update at the same time.
        resolved_claims.update(op["annot_id"] for prior in prior_works.values() for op in prior["ops"]
                               if op["op"] == "remove_editorial_annot")
        path = root / "CHANGELOG.md"
        originals[path] = path.read_bytes()
        outputs[path] = _changelog_update(originals[path], resolved_claims & CHANGELOG_CLAIMS.keys())
        summary["pending_changelog_claims"] = sorted(CHANGELOG_CLAIMS.keys() - resolved_claims)

    for row in work_rows:
        key = row["work_key"]
        prior = prior_works.get(key, {})
        if not row["ops"] and not row["decisions_applied"] and row["sha256_before"] == row["sha256_after"]:
            continue
        accumulated = prior.get("sha256_after") == row["sha256_before"]
        same_packet = accumulated and prior.get("packet_sha256") == packet_digest
        prior_works[key] = {"work_key": key, "mei_file": row["mei_file"], "packet_sha256": packet_digest,
                            "sha256_before": prior["sha256_before"] if accumulated else row["sha256_before"],
                            "sha256_after": row["sha256_after"], "ops": (prior["ops"] if accumulated else []) + row["ops"],
                            "decisions_applied": {**(prior.get("decisions_applied", {}) if accumulated else {}),
                                                  **row["decisions_applied"]},
                            "packet_decisions": {**(prior.get("packet_decisions", {}) if same_packet else {}),
                                                 **row["decisions_applied"]}}
    if not dry_run and (any(row["decisions_applied"] or row["ops"] for row in work_rows) or reopen):
        outputs[ledger] = _json_bytes({"schema_version": 1, "applied_utc": now,
                                      "packet_path": str(packet_path.resolve()), "decisions_path": str(decisions_path.resolve()),
                                      "allow_optical_override": allow_optical_override,
                                      "works": list(prior_works.values())})
        outputs[position_decisions] = _json_bytes({"schema_version": 1, "updated_utc": now,
                                                   "decisions": list(position_records.values())})
    if not dry_run:
        for path in outputs:
            if path not in originals:
                originals[path] = path.read_bytes() if path.exists() else None
        _publish(outputs, originals)
    summary["ok"] = True
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packet", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--position-decisions", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-optical-override", action="store_true")
    parser.add_argument("--reopen-102-103", action="store_true")
    parser.add_argument("--update-changelog", action="store_true")
    parser.add_argument("--strict-print-guard", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = apply_packet(args.packet, args.decisions, ledger=args.ledger, position_decisions=args.position_decisions,
                              dry_run=args.dry_run, allow_optical_override=args.allow_optical_override,
                              reopen_102_103=args.reopen_102_103, update_changelog=args.update_changelog,
                              strict_print_guard=args.strict_print_guard)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError, etree.LxmlError) as exc:
        result = {"ok": False, "dry_run": args.dry_run, "errors": [str(exc)]}
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
