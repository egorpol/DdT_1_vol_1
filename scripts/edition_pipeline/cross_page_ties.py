"""Pure-stdlib cross-page tie seam helpers shared by assembly and patch ops."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"

_TIME_CONSUMING_TAGS = frozenset({"note", "chord", "rest", "mRest", "space", "mSpace"})
_TIME_CONTAINER_TAGS = frozenset({"beam", "tuplet", "bTrem", "fTrem", "ligature"})
_NON_TIME_TAGS = frozenset({"clef", "custos", "sb", "pb", "barLine"})


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _enclosing(el: ET.Element, parents: dict[ET.Element, ET.Element], tag: str) -> ET.Element | None:
    cur: ET.Element | None = el
    while cur is not None:
        if _local(cur.tag) == tag:
            return cur
        cur = parents.get(cur)
    return None


def _effective_staff(el: ET.Element, parents: dict[ET.Element, ET.Element]) -> str:
    if _local(el.tag) == "note":
        if el.get("staff"):
            return str(el.get("staff"))
        chord = _enclosing(el, parents, "chord")
        if chord is not None and chord.get("staff"):
            return str(chord.get("staff"))
        staff = _enclosing(el, parents, "staff")
        return str(staff.get("n") or "") if staff is not None else ""
    if el.get("staff"):
        return str(el.get("staff"))
    staff = _enclosing(el, parents, "staff")
    return str(staff.get("n") or "") if staff is not None else ""


def _flatten_layer_events(layer: ET.Element) -> list[ET.Element]:
    events: list[ET.Element] = []

    def _walk(container: ET.Element) -> None:
        for child in container:
            if not isinstance(child.tag, str):
                continue
            tag = _local(child.tag)
            if tag in _NON_TIME_TAGS:
                continue
            if tag in _TIME_CONTAINER_TAGS:
                _walk(child)
                continue
            if tag in _TIME_CONSUMING_TAGS:
                events.append(child)

    _walk(layer)
    return events


def _time_unit(el: ET.Element, parents: dict[ET.Element, ET.Element]) -> ET.Element:
    chord = _enclosing(el, parents, "chord")
    return chord if chord is not None else el


def _require_temporal_edge(
    el: ET.Element,
    *,
    parents: dict[ET.Element, ET.Element],
    edge: str,
    index: int,
    label: str,
) -> None:
    layer = _enclosing(el, parents, "layer")
    if layer is None:
        raise ValueError(f"cross_page_ties[{index}]: {label} is not inside a <layer>")
    events = _flatten_layer_events(layer)
    if not events:
        raise ValueError(f"cross_page_ties[{index}]: {label} layer has no time-consuming events")
    unit = _time_unit(el, parents)
    expected = events[-1] if edge == "last" else events[0]
    if unit is not expected:
        raise ValueError(
            f"cross_page_ties[{index}]: {label} is not the {edge} time-consuming event in its layer"
        )


def _child_notes(el: ET.Element, parents: dict[ET.Element, ET.Element]) -> list[tuple[ET.Element, str, str, str]]:
    if _local(el.tag) == "note":
        return [(el, _effective_staff(el, parents), str(el.get("pname") or ""), str(el.get("oct") or ""))]
    return [
        (note, _effective_staff(note, parents), str(note.get("pname") or ""), str(note.get("oct") or ""))
        for note in el.findall(f"{MEI}note")
    ]


def _match_note_pairs(
    start_el: ET.Element,
    end_el: ET.Element,
    parents: dict[ET.Element, ET.Element],
    index: int,
) -> list[tuple[ET.Element, ET.Element]]:
    start_notes = _child_notes(start_el, parents)
    end_notes = _child_notes(end_el, parents)
    start_tag = _local(start_el.tag)
    end_tag = _local(end_el.tag)
    if start_tag == "note" and end_tag == "note":
        if (start_notes[0][1], start_notes[0][2], start_notes[0][3]) != (end_notes[0][1], end_notes[0][2], end_notes[0][3]) and (
            start_notes[0][2], start_notes[0][3]
        ) != (end_notes[0][2], end_notes[0][3]):
            raise ValueError(f"cross_page_ties[{index}]: pitch mismatch")
        if start_notes[0][1] != end_notes[0][1]:
            raise ValueError(
                f"cross_page_ties[{index}]: staff mismatch {start_notes[0][1]!r} vs {end_notes[0][1]!r}"
            )
        if (start_notes[0][2], start_notes[0][3]) != (end_notes[0][2], end_notes[0][3]):
            raise ValueError(f"cross_page_ties[{index}]: pitch mismatch")
        return [(start_notes[0][0], end_notes[0][0])]
    if start_tag == "note" or end_tag == "note":
        note = start_notes[0] if start_tag == "note" else end_notes[0]
        others = end_notes if start_tag == "note" else start_notes
        matches = [item for item in others if item[1:] == note[1:]]
        if len(matches) != 1:
            raise ValueError(
                f"cross_page_ties[{index}]: expected exactly one matching chord note for {note[1:]}, found {len(matches)}"
            )
        return [(note[0], matches[0][0])] if start_tag == "note" else [(matches[0][0], note[0])]
    used: set[int] = set()
    pairs: list[tuple[ET.Element, ET.Element]] = []
    for start_note in start_notes:
        matches = [i for i, end_note in enumerate(end_notes) if i not in used and end_note[1:] == start_note[1:]]
        if len(matches) != 1:
            raise ValueError(
                f"cross_page_ties[{index}]: chord endpoints are not a 1-to-1 match on (staff, pname, oct)"
            )
        used.add(matches[0])
        pairs.append((start_note[0], end_notes[matches[0]][0]))
    if len(used) != len(end_notes):
        raise ValueError(
            f"cross_page_ties[{index}]: chord endpoints are not a 1-to-1 match on (staff, pname, oct)"
        )
    return pairs


def allocate_cross_page_tie_id(
    *,
    from_page: int,
    to_page: int,
    staff: str,
    used_ids: set[str],
    seam_counts: dict[tuple[int, int, str], int],
    declared_id: str | None = None,
    pair_index: int = 0,
    pair_count: int = 1,
    index: int = 0,
) -> str:
    if declared_id and pair_index == 0 and pair_count == 1:
        if declared_id in used_ids:
            raise ValueError(f"cross_page_ties[{index}]: id {declared_id!r} already exists")
        return declared_id
    if declared_id and (pair_index > 0 or pair_count > 1):
        if pair_index == 0:
            if declared_id in used_ids:
                raise ValueError(f"cross_page_ties[{index}]: id {declared_id!r} already exists")
            return declared_id
        tie_id = f"{declared_id}_{pair_index + 1}"
        if tie_id in used_ids:
            raise ValueError(f"cross_page_ties[{index}]: id {tie_id!r} already exists")
        return tie_id
    seam = (from_page, to_page, staff)
    seam_counts[seam] = seam_counts.get(seam, 0) + 1
    base = f"tie_crosspage_p{from_page}_p{to_page}_s{staff}"
    tie_id = base if seam_counts[seam] == 1 else f"{base}_{seam_counts[seam]}"
    if tie_id in used_ids:
        n = max(2, seam_counts[seam])
        while f"{base}_{n}" in used_ids:
            n += 1
        tie_id = f"{base}_{n}"
    return tie_id


def _normalize_idref(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = str(raw)
    if not text:
        return text
    return "#" + text.removeprefix("#")


def existing_tie_pairs(root: ET.Element) -> set[tuple[str | None, str | None]]:
    return {
        (_normalize_idref(el.get("startid")), _normalize_idref(el.get("endid")))
        for el in root.iter()
        if isinstance(el.tag, str) and _local(el.tag) == "tie"
    }


def emit_cross_page_tie_elements(
    *,
    start_measure: ET.Element,
    note_pairs: list[tuple[ET.Element, ET.Element]],
    pair_staves: list[str],
    from_page: int,
    to_page: int,
    raw: dict[str, Any],
    used_ids: set[str],
    existing_pairs: set[tuple[str | None, str | None]],
    seam_counts: dict[tuple[int, int, str], int],
    index: int = 0,
    id_index: dict[str, ET.Element] | None = None,
) -> list[str]:
    applied: list[str] = []
    declared_id = str(raw["id"]) if raw.get("id") else None
    for pair_index, ((start_note, end_note), pair_staff) in enumerate(zip(note_pairs, pair_staves)):
        start_note_id = start_note.get(XML_ID)
        end_note_id = end_note.get(XML_ID)
        if not start_note_id or not end_note_id:
            raise ValueError(f"cross_page_ties[{index}]: matched notes must have xml:id values")
        pair = (f"#{start_note_id}", f"#{end_note_id}")
        if pair in existing_pairs:
            raise ValueError(f"cross_page_ties[{index}]: a <tie> with startid/endid {pair} already exists")
        tie_id = allocate_cross_page_tie_id(
            from_page=from_page,
            to_page=to_page,
            staff=pair_staff,
            used_ids=used_ids,
            seam_counts=seam_counts,
            declared_id=declared_id,
            pair_index=pair_index,
            pair_count=len(note_pairs),
            index=index,
        )
        attrs = {XML_ID: tie_id, "startid": f"#{start_note_id}", "endid": f"#{end_note_id}"}
        if raw.get("curvedir"):
            attrs["curvedir"] = str(raw["curvedir"])
        tie_el = ET.Element(f"{MEI}tie", attrs)
        start_measure.append(tie_el)
        used_ids.add(tie_id)
        existing_pairs.add(pair)
        applied.append(tie_id)
        if id_index is not None:
            id_index[tie_id] = tie_el
    return applied
