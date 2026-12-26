"""Pure-stdlib typed operation registry for editorial patch ops.

Single source of truth for operation names, scopes, stages, field schemas,
legacy aliases, JSON Schema generation, and prompt references. Safe to import
under ``python3 -S``. Does not import lxml, verovio, camat, replay, or finalize.
"""
from __future__ import annotations

import re
from typing import Any

from ai_editorial_loop.dsl import VALID_DURS, validate_staff_key, DSLSyntaxError

NCNAME_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")
LAYER_KEY_RE = re.compile(r"^[1-9][0-9]*$")
OCT_RE = re.compile(r"^[0-8]$")
VALID_PNAMES = frozenset("abcdefg")
VALID_BARLINES = frozenset({
    "single", "dbl", "end", "rptstart", "rptend", "rptboth", "invis", "dashed", "dotted", None, "",
})
VALID_METCON = frozenset({"true", "false", None, ""})
VALID_CURVEDIR = frozenset({"above", "below"})
VALID_ACCIDS = frozenset({
    "s", "f", "n", "ss", "ff", "#", "##", "x", "b", "bb", None, "",
})
VALID_CLEF_SHAPES = frozenset({"G", "F", "C", "g", "f", "c"})
VALID_CLEF_LINES = frozenset({"1", "2", "3", "4", "5", 1, 2, 3, 4, 5})
VALID_STEM_DIR = frozenset({"up", "down", "", None})
VALID_PLACE = frozenset({"above", "below"})
VALID_POSITION = frozenset({"start", "end"})
VALID_TUPLET_PLACE = frozenset({"above", "below"})
VALID_NUM_FORMAT = frozenset({"count", "ratio"})
CONSERVATION_CATEGORIES = frozenset({
    "dropped_staves", "slur", "fing", "beamSpan", "arpeg", "dynam", "dir", "harm",
    "tempo", "repeatMark", "ornam", "trill", "mordent", "turn", "cross_bar_tie",
    "tie_curvedir", "tuplet_visibility", "breaksec",
})

ALL_STAGES = frozenset({"stage2", "stage3b", "work", "cli"})
PAGE_STAGES = ALL_STAGES
CROSS_PAGE_STAGES = frozenset({"stage3b", "work", "cli"})


class OpValidationError(ValueError):
    """Raised when a typed patch operation fails closed-object validation."""


def _err(message: str) -> None:
    raise OpValidationError(message)


def _is_int(value: Any) -> bool:
    return type(value) is int


def _require_nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _err(f"{label} must be a non-empty string, got {value!r}")
    return value


def _strip_hash(value: str) -> str:
    text = value.strip()
    return text[1:] if text.startswith("#") else text


def _require_id(value: Any, label: str, *, allow_hash: bool = True) -> str:
    text = _require_nonempty_str(value, label)
    raw = _strip_hash(text) if allow_hash else text
    if not raw or not NCNAME_RE.fullmatch(raw):
        _err(f"{label} must be a valid XML NCName, got {value!r}")
    return raw


def _require_staff(value: Any, label: str) -> str:
    try:
        return validate_staff_key(value)
    except DSLSyntaxError as exc:
        raise OpValidationError(f"{label}: {exc}") from exc


def _require_layer(value: Any, label: str) -> str:
    if not isinstance(value, str) or not LAYER_KEY_RE.fullmatch(value):
        _err(f"{label} must be a canonical positive ASCII integer string, got {value!r}")
    return value


def _require_oct(value: Any, label: str) -> None:
    if type(value) is bool:
        _err(f"{label} must not be a boolean")
    if _is_int(value):
        if not 0 <= value <= 8:
            _err(f"{label} out of range: {value!r}")
        return
    if isinstance(value, str) and OCT_RE.fullmatch(value):
        return
    _err(f"{label} must be int 0..8 or digit string '0'..'8', got {value!r}")


def _require_dots(value: Any, label: str) -> None:
    if value is None:
        return
    if type(value) is bool:
        _err(f"{label} must not be a boolean")
    if _is_int(value):
        if value not in (0, 1, 2):
            _err(f"{label} out of range: {value!r}")
        return
    if isinstance(value, str) and value in {"0", "1", "2", ""}:
        return
    _err(f"{label} must be int 0..2, digit string, or None, got {value!r}")


def _require_pname(value: Any, label: str) -> None:
    if not isinstance(value, str) or value.lower() not in VALID_PNAMES:
        _err(f"{label} must be a pitch letter a..g, got {value!r}")


def _require_dur(value: Any, label: str) -> None:
    if type(value) is bool or not isinstance(value, (str, int)):
        _err(f"{label} must be a valid duration, got {value!r}")
    if str(value) not in VALID_DURS:
        _err(f"{label} must be a valid duration, got {value!r}")


def _enum_member(value: Any, allowed: Any, label: str) -> None:
    if isinstance(value, (list, dict)):
        _err(f"{label} has invalid type {type(value).__name__}: {value!r}")
    try:
        ok = value in allowed
    except TypeError:
        _err(f"{label} is not a comparable enum value, got {value!r}")
    if not ok:
        _err(f"{label} is not a valid value, got {value!r}")


def _require_accid(value: Any, label: str) -> None:
    if value is not None and not isinstance(value, str):
        _err(f"{label} is not a valid accidental, got {value!r}")
    _enum_member(value, VALID_ACCIDS, label)


def _require_bool_or_none(value: Any, label: str) -> None:
    if value is None:
        return
    if type(value) is not bool:
        _err(f"{label} must be a boolean or None, got {value!r}")


def _require_positive_int(value: Any, label: str) -> None:
    if type(value) is bool or type(value) is not int or value < 1:
        _err(f"{label} must be a positive integer, got {value!r}")


def _require_page_int(value: Any, label: str) -> int:
    if type(value) is bool or type(value) is not int or value < 1:
        _err(f"{label} must be an integer > 0, got {value!r}")
    return value


def _optional_staff(op: dict[str, Any], key: str, name: str) -> None:
    if key not in op:
        return
    _require_staff(op[key], f"{name}.{key}")


def _optional_layer(op: dict[str, Any], key: str, name: str) -> None:
    if key not in op:
        return
    _require_layer(op[key], f"{name}.{key}")


def _present(op: dict[str, Any], key: str) -> bool:
    return key in op


def _reject_explicit_null(op: dict[str, Any], key: str, label: str) -> None:
    if key in op and op[key] in (None, ""):
        _err(f"{label} was supplied as {op[key]!r}; omit the key instead")


def _optional_id(op: dict[str, Any], key: str, label: str, *, allow_hash: bool = True) -> None:
    if key not in op:
        return
    _require_id(op.get(key), label, allow_hash=allow_hash)


def _xor(op: dict[str, Any], name: str, groups: list[tuple[str, ...]], *, required: bool = True) -> None:
    supplied = []
    for group in groups:
        present_keys = [key for key in group if key in op]
        if len(group) > 1 and present_keys and len(present_keys) != len(group):
            _err(f"{name}: incomplete alias group {group}")
        if present_keys and len(present_keys) == len(group):
            supplied.append(group)
    if len(supplied) > 1:
        _err(f"{name}: mutually exclusive aliases supplied together: {supplied}")
    if required and not supplied:
        _err(f"{name}: requires one of {groups}")


def _validate_id_list(value: Any, label: str) -> None:
    if not isinstance(value, list) or not value:
        _err(f"{label} must be a non-empty list of ids")
    for item in value:
        _require_id(item, label)


def _validate_plist(value: Any, label: str) -> None:
    if isinstance(value, list):
        if not value or not all(isinstance(item, str) and item.strip() for item in value):
            _err(f"{label} must be a non-empty list of id strings")
        for item in value:
            _require_id(item, label)
        return
    if isinstance(value, str) and value.strip():
        for tok in value.split():
            _require_id(tok, label)
        return
    _err(f"{label} must be a list of ids or a space-separated id string")


def _validate_staff_dsl(value: Any, label: str) -> None:
    if not isinstance(value, dict) or not value:
        _err(f"{label} must be a non-empty staff_dsl object")
    for key, layers in value.items():
        _require_staff(key, f"{label} staff key")
        if isinstance(layers, str):
            if not layers.strip():
                _err(f"{label}[{key!r}] must be a non-empty DSL string")
            continue
        if not isinstance(layers, list) or not layers:
            _err(f"{label}[{key!r}] must be a DSL string or non-empty list of strings")
        if any(not isinstance(item, str) or not item.strip() for item in layers):
            _err(f"{label}[{key!r}] entries must be non-empty strings")


def _validate_allow_drop(value: Any, label: str) -> None:
    if type(value) is bool:
        return
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        unknown = [item for item in value if item not in CONSERVATION_CATEGORIES]
        if unknown:
            _err(f"{label} contains unknown conservation categories: {unknown}")
        return
    _err(f"{label} must be a bool or a non-empty list of conservation category strings")


def _check_keys(op: dict[str, Any], name: str, allowed: set[str]) -> None:
    extra = set(op) - allowed - {"op"}
    if extra:
        _err(f"{name}: unknown extra keys {sorted(extra)}")


def _op_set_pitch(op: dict[str, Any]) -> None:
    _check_keys(op, "set_pitch", {"note_id", "pname", "oct", "accid"})
    _require_id(op.get("note_id"), "set_pitch.note_id")
    _require_pname(op.get("pname"), "set_pitch.pname")
    if "oct" not in op:
        _err("set_pitch.oct is required")
    _require_oct(op.get("oct"), "set_pitch.oct")
    if "accid" in op:
        _require_accid(op.get("accid"), "set_pitch.accid")


def _op_set_dur(op: dict[str, Any]) -> None:
    _check_keys(op, "set_dur", {"event_id", "note_id", "dur", "dots"})
    _xor(op, "set_dur", [("event_id",), ("note_id",)])
    if _present(op, "event_id"):
        _require_id(op.get("event_id"), "set_dur.event_id")
    if _present(op, "note_id"):
        _require_id(op.get("note_id"), "set_dur.note_id")
    _require_dur(op.get("dur"), "set_dur.dur")
    if "dots" in op:
        _require_dots(op.get("dots"), "set_dur.dots")


def _op_set_accid(op: dict[str, Any]) -> None:
    _check_keys(op, "set_accid", {"note_id", "accid", "accid_ges"})
    _require_id(op.get("note_id"), "set_accid.note_id")
    if "accid" in op:
        _require_accid(op.get("accid"), "set_accid.accid")
    if "accid_ges" in op:
        _require_accid(op.get("accid_ges"), "set_accid.accid_ges")


def _op_add_tie(op: dict[str, Any]) -> None:
    _check_keys(op, "add_tie", {"startid", "endid", "measure_id", "curvedir"})
    _require_id(op.get("startid"), "add_tie.startid")
    _require_id(op.get("endid"), "add_tie.endid")
    _optional_id(op, "measure_id", "add_tie.measure_id")
    if "curvedir" in op:
        if op.get("curvedir") is None or not isinstance(op.get("curvedir"), str) or op.get("curvedir") not in VALID_CURVEDIR:
            _err(f"add_tie.curvedir must be 'above' or 'below', got {op.get('curvedir')!r}")


def _op_remove_tie(op: dict[str, Any]) -> None:
    _check_keys(op, "remove_tie", {"tie_id", "startid", "endid"})
    _xor(op, "remove_tie", [("tie_id",), ("startid", "endid")])
    if "tie_id" in op:
        _require_id(op.get("tie_id"), "remove_tie.tie_id")
    if "startid" in op:
        _require_id(op.get("startid"), "remove_tie.startid")
    if "endid" in op:
        _require_id(op.get("endid"), "remove_tie.endid")


def _op_add_slur(op: dict[str, Any]) -> None:
    _check_keys(op, "add_slur", {"startid", "endid", "measure_id", "staff_n", "curvedir"})
    _require_id(op.get("startid"), "add_slur.startid")
    _require_id(op.get("endid"), "add_slur.endid")
    _optional_id(op, "measure_id", "add_slur.measure_id")
    _optional_staff(op, "staff_n", "add_slur")
    if "curvedir" in op:
        if op.get("curvedir") is None or not isinstance(op.get("curvedir"), str) or op.get("curvedir") not in VALID_CURVEDIR:
            _err(f"add_slur.curvedir must be 'above' or 'below', got {op.get('curvedir')!r}")


def _op_remove_slur(op: dict[str, Any]) -> None:
    _check_keys(op, "remove_slur", {"slur_id"})
    _require_id(op.get("slur_id"), "remove_slur.slur_id")


def _op_add_dir(op: dict[str, Any]) -> None:
    _check_keys(op, "add_dir", {"measure_id", "text", "staff_n", "place", "tstamp"})
    _require_id(op.get("measure_id"), "add_dir.measure_id")
    _require_nonempty_str(op.get("text"), "add_dir.text")
    _optional_staff(op, "staff_n", "add_dir")
    if "place" in op:
        if not isinstance(op.get("place"), str) or op.get("place") not in VALID_PLACE:
            _err(f"add_dir.place must be 'above' or 'below', got {op.get('place')!r}")
    if "tstamp" in op:
        if type(op.get("tstamp")) is bool or not isinstance(op.get("tstamp"), (str, int, float)):
            _err(f"add_dir.tstamp must be a string or number, got {op.get('tstamp')!r}")
        if op.get("tstamp") in (None, ""):
            _err(f"add_dir.tstamp was supplied as {op.get('tstamp')!r}; omit the key instead")


def _op_insert_breve_rest(op: dict[str, Any]) -> None:
    _check_keys(op, "insert_breve_rest", {"measure_id", "staff_n", "layer_n", "before_id", "after_id", "position"})
    _require_id(op.get("measure_id"), "insert_breve_rest.measure_id")
    _optional_staff(op, "staff_n", "insert_breve_rest")
    _optional_layer(op, "layer_n", "insert_breve_rest")
    for key in ("before_id", "after_id"):
        _optional_id(op, key, f"insert_breve_rest.{key}")
    if "position" in op:
        if not isinstance(op.get("position"), str) or op.get("position") not in VALID_POSITION:
            _err(f"insert_breve_rest.position must be 'start' or 'end', got {op.get('position')!r}")


def _op_remove_space(op: dict[str, Any]) -> None:
    _check_keys(op, "remove_space", {"space_id", "measure_id", "staff_n", "layer_n"})
    _xor(op, "remove_space", [("space_id",), ("measure_id",)])
    if "space_id" in op:
        _require_id(op.get("space_id"), "remove_space.space_id")
        if "staff_n" in op or "layer_n" in op:
            _err("remove_space: staff_n/layer_n are only allowed with measure_id")
    if "measure_id" in op:
        _require_id(op.get("measure_id"), "remove_space.measure_id")
        _optional_staff(op, "staff_n", "remove_space")
        _optional_layer(op, "layer_n", "remove_space")


def _op_replace_with_mrest(op: dict[str, Any]) -> None:
    _check_keys(op, "replace_with_mrest", {"measure_id", "staff_n"})
    _require_id(op.get("measure_id"), "replace_with_mrest.measure_id")
    if "staff_n" not in op:
        _err("replace_with_mrest.staff_n is required")
    _require_staff(op.get("staff_n"), "replace_with_mrest.staff_n")


def _op_set_clef(op: dict[str, Any]) -> None:
    _check_keys(op, "set_clef", {
        "shape", "line", "staff_n", "target", "measure_id", "layer_n", "before_id", "after_id", "position",
    })
    shape = str(op.get("shape", "")).upper()
    line = str(op.get("line", ""))
    if shape not in {"G", "F", "C"} or line not in {"1", "2", "3", "4", "5"}:
        _err(f"set_clef: invalid shape={op.get('shape')!r}, line={op.get('line')!r}")
    if "staff_n" not in op:
        _err("set_clef.staff_n is required")
    _require_staff(op.get("staff_n"), "set_clef.staff_n")
    if "target" in op:
        if not isinstance(op.get("target"), str) or op.get("target") not in {"measure", "scoreDef"}:
            _err(f"set_clef.target must be 'measure' or 'scoreDef', got {op.get('target')!r}")
    _optional_id(op, "measure_id", "set_clef.measure_id")
    _optional_layer(op, "layer_n", "set_clef")
    for key in ("before_id", "after_id"):
        _optional_id(op, key, f"set_clef.{key}")
    if "position" in op:
        if not isinstance(op.get("position"), str) or op.get("position") not in VALID_POSITION:
            _err(f"set_clef.position must be 'start' or 'end', got {op.get('position')!r}")


def _op_move_note_layer(op: dict[str, Any]) -> None:
    _check_keys(op, "move_note_layer", {
        "event_id", "note_id", "target_staff_n", "target_layer_n", "before_id", "after_id", "position",
    })
    _xor(op, "move_note_layer", [("event_id",), ("note_id",)])
    if _present(op, "event_id"):
        _require_id(op.get("event_id"), "move_note_layer.event_id")
    if _present(op, "note_id"):
        _require_id(op.get("note_id"), "move_note_layer.note_id")
    if "target_layer_n" not in op:
        _err("move_note_layer.target_layer_n is required")
    _require_layer(op.get("target_layer_n"), "move_note_layer.target_layer_n")
    _optional_staff(op, "target_staff_n", "move_note_layer")
    for key in ("before_id", "after_id"):
        _optional_id(op, key, f"move_note_layer.{key}")
    if "position" in op:
        if not isinstance(op.get("position"), str) or op.get("position") not in VALID_POSITION:
            _err(f"move_note_layer.position must be 'start' or 'end', got {op.get('position')!r}")


def _op_delete_event(op: dict[str, Any]) -> None:
    _check_keys(op, "delete_event", {"event_id"})
    _require_id(op.get("event_id"), "delete_event.event_id")


def _op_set_barline(op: dict[str, Any]) -> None:
    _check_keys(op, "set_barline", {"measure_id", "right", "left"})
    _require_id(op.get("measure_id"), "set_barline.measure_id")
    if "right" not in op and "left" not in op:
        _err("set_barline requires right and/or left")
    for attr in ("right", "left"):
        if attr in op:
            value = op.get(attr)
            if value is not None and not isinstance(value, str):
                _err(f"set_barline: invalid {attr}={value!r}")
            _enum_member(value, VALID_BARLINES, f"set_barline.{attr}")


def _op_set_meter(op: dict[str, Any]) -> None:
    _check_keys(op, "set_meter", {"count", "unit", "sym", "measure_id"})
    count, unit = op.get("count"), op.get("unit")
    if type(count) is bool or type(unit) is bool:
        _err("set_meter count/unit must not be boolean")
    if not isinstance(count, (str, int)) or not isinstance(unit, (str, int)):
        _err(f"set_meter: count={count!r}, unit={unit!r} must be digits")
    if not re.fullmatch(r"[1-9][0-9]*", str(count)) or not re.fullmatch(r"[1-9][0-9]*", str(unit)):
        _err(f"set_meter: count={count!r}, unit={unit!r} must be positive digits")
    if "sym" in op:
        if op.get("sym") is not None and not isinstance(op.get("sym"), str):
            _err(f"set_meter: invalid sym={op.get('sym')!r}")
        if op.get("sym") not in (None, "", "cut", "common"):
            _err(f"set_meter: invalid sym={op.get('sym')!r}")
    _optional_id(op, "measure_id", "set_meter.measure_id")


def _op_add_fermata(op: dict[str, Any]) -> None:
    _check_keys(op, "add_fermata", {"measure_id", "startid", "staff_n"})
    _require_id(op.get("measure_id"), "add_fermata.measure_id")
    _require_id(op.get("startid"), "add_fermata.startid")
    _optional_staff(op, "staff_n", "add_fermata")


def _op_add_editorial_annot(op: dict[str, Any]) -> None:
    _check_keys(op, "add_editorial_annot", {
        "measure_id", "label", "text", "plist", "annot_id", "resp", "source",
    })
    _require_id(op.get("measure_id"), "add_editorial_annot.measure_id")
    _require_nonempty_str(op.get("text"), "add_editorial_annot.text")
    if "plist" not in op:
        _err("add_editorial_annot.plist is required")
    _validate_plist(op.get("plist"), "add_editorial_annot.plist")
    _optional_id(op, "annot_id", "add_editorial_annot.annot_id", allow_hash=False)
    if "label" in op and (not isinstance(op.get("label"), str) or not str(op.get("label")).strip()):
        _err("add_editorial_annot.label must be a non-empty string")
    if "resp" in op and (not isinstance(op.get("resp"), str) or not str(op.get("resp")).strip()):
        _err("add_editorial_annot.resp must be a non-empty string")
    if "source" in op and (not isinstance(op.get("source"), str) or not str(op.get("source")).strip()):
        _err("add_editorial_annot.source must be a non-empty string")


def _op_remove_editorial_annot(op: dict[str, Any]) -> None:
    _check_keys(op, "remove_editorial_annot", {"annot_id"})
    _require_id(op.get("annot_id"), "remove_editorial_annot.annot_id")


def _op_update_editorial_annot(op: dict[str, Any]) -> None:
    _check_keys(op, "update_editorial_annot", {"annot_id", "text", "resp", "plist", "label", "source"})
    _require_id(op.get("annot_id"), "update_editorial_annot.annot_id")
    updates = [key for key in ("text", "resp", "plist", "label", "source") if key in op]
    if not updates:
        _err("update_editorial_annot: supply at least one annotation field")
    if "plist" in op:
        _validate_plist(op.get("plist"), "update_editorial_annot.plist")
    for key in ("text", "resp", "label"):
        if key in op and (not isinstance(op.get(key), str) or not str(op.get(key)).strip()):
            _err(f"update_editorial_annot.{key} must be a non-empty string")
    if "source" in op and op.get("source") is not None and not isinstance(op.get("source"), str):
        _err("update_editorial_annot.source must be a string or None")


def _op_set_cross_staff(op: dict[str, Any]) -> None:
    _check_keys(op, "set_cross_staff", {
        "event_ids", "event_id", "note_id", "staff_n", "stem_dir", "ploc", "oloc",
    })
    _xor(op, "set_cross_staff", [("event_ids",), ("event_id",), ("note_id",)])
    if "event_ids" in op:
        _validate_id_list(op.get("event_ids"), "set_cross_staff.event_ids")
    if "event_id" in op:
        _require_id(op.get("event_id"), "set_cross_staff.event_id")
    if "note_id" in op:
        _require_id(op.get("note_id"), "set_cross_staff.note_id")
    _optional_staff(op, "staff_n", "set_cross_staff")
    if "stem_dir" in op:
        if op.get("stem_dir") is not None and not isinstance(op.get("stem_dir"), str):
            _err(f"set_cross_staff.stem_dir invalid: {op.get('stem_dir')!r}")
        _enum_member(op.get("stem_dir"), VALID_STEM_DIR, "set_cross_staff.stem_dir")
    if ("ploc" in op) != ("oloc" in op):
        _err("set_cross_staff: ploc and oloc must be provided together")
    if "ploc" in op or "oloc" in op:
        _require_pname(op.get("ploc"), "set_cross_staff.ploc")
        _require_oct(op.get("oloc"), "set_cross_staff.oloc")
    if not any(key in op for key in ("staff_n", "stem_dir", "ploc", "oloc")):
        _err("set_cross_staff requires staff_n, stem_dir, or ploc/oloc")


def _op_replace_layer_dsl(op: dict[str, Any]) -> None:
    _check_keys(op, "replace_layer_dsl", {
        "measure_id", "staff_n", "layer_n", "dsl", "allow_drop_controls",
    })
    _require_id(op.get("measure_id"), "replace_layer_dsl.measure_id")
    _optional_staff(op, "staff_n", "replace_layer_dsl")
    _optional_layer(op, "layer_n", "replace_layer_dsl")
    _require_nonempty_str(op.get("dsl"), "replace_layer_dsl.dsl")
    if "allow_drop_controls" in op:
        _validate_allow_drop(op.get("allow_drop_controls"), "replace_layer_dsl.allow_drop_controls")


def _op_replace_measure_dsl(op: dict[str, Any]) -> None:
    _check_keys(op, "replace_measure_dsl", {
        "measure_id", "staff_dsl", "right", "left", "metcon", "allow_drop_controls",
    })
    _require_id(op.get("measure_id"), "replace_measure_dsl.measure_id")
    _validate_staff_dsl(op.get("staff_dsl"), "replace_measure_dsl.staff_dsl")
    for attr, allowed in (("right", VALID_BARLINES), ("left", VALID_BARLINES), ("metcon", VALID_METCON)):
        if attr in op:
            value = op.get(attr)
            if value is not None and not isinstance(value, str):
                _err(f"replace_measure_dsl: invalid {attr}={value!r}")
            try:
                ok = value in allowed
            except TypeError:
                ok = False
            if not ok:
                _err(f"replace_measure_dsl: invalid {attr}={value!r}")
    if "allow_drop_controls" in op:
        _validate_allow_drop(op.get("allow_drop_controls"), "replace_measure_dsl.allow_drop_controls")


def _op_set_breaksec(op: dict[str, Any]) -> None:
    _check_keys(op, "set_breaksec", {"event_id", "note_id", "breaksec"})
    _xor(op, "set_breaksec", [("event_id",), ("note_id",)])
    if _present(op, "event_id"):
        _require_id(op.get("event_id"), "set_breaksec.event_id")
    if _present(op, "note_id"):
        _require_id(op.get("note_id"), "set_breaksec.note_id")
    if "breaksec" not in op:
        _err("set_breaksec.breaksec is required")
    value = op.get("breaksec")
    if value is None:
        return
    if type(value) is bool or type(value) is not int or value < 1:
        _err(f"set_breaksec.breaksec must be a positive int or None, got {value!r}")


def _op_set_tuplet_visibility(op: dict[str, Any]) -> None:
    _check_keys(op, "set_tuplet_visibility", {
        "tuplet_id", "num_visible", "bracket_visible", "num_place", "bracket_place", "num_format",
    })
    _require_id(op.get("tuplet_id"), "set_tuplet_visibility.tuplet_id")
    fields = ("num_visible", "bracket_visible", "num_place", "bracket_place", "num_format")
    if not any(key in op for key in fields):
        _err("set_tuplet_visibility requires at least one visibility/placement field")
    if "num_visible" in op:
        _require_bool_or_none(op.get("num_visible"), "set_tuplet_visibility.num_visible")
    if "bracket_visible" in op:
        _require_bool_or_none(op.get("bracket_visible"), "set_tuplet_visibility.bracket_visible")
    for key in ("num_place", "bracket_place"):
        if key in op and op.get(key) is not None:
            if not isinstance(op.get(key), str) or op.get(key) not in VALID_TUPLET_PLACE:
                _err(f"set_tuplet_visibility.{key} must be 'above', 'below', or None")
    if "num_format" in op and op.get("num_format") is not None:
        if not isinstance(op.get("num_format"), str) or op.get("num_format") not in VALID_NUM_FORMAT:
            _err("set_tuplet_visibility.num_format must be 'count', 'ratio', or None")


def _op_set_curvedir(op: dict[str, Any]) -> None:
    _check_keys(op, "set_curvedir", {
        "control_id", "tie_id", "slur_id", "startid", "endid", "target_tag", "curvedir",
    })
    id_groups = [("control_id",), ("tie_id",), ("slur_id",)]
    pair = ("startid", "endid")
    supplied_ids = [g for g in id_groups if g[0] in op]
    pair_supplied = all(key in op for key in pair)
    pair_partial = any(key in op for key in pair) and not pair_supplied
    if pair_partial:
        _err("set_curvedir: startid and endid must be supplied together")
    if len(supplied_ids) + (1 if pair_supplied else 0) != 1:
        _err("set_curvedir: target via (control_id XOR tie_id XOR slur_id) XOR (startid + endid)")
    for group in supplied_ids:
        _require_id(op.get(group[0]), f"set_curvedir.{group[0]}")
    if pair_supplied:
        _require_id(op.get("startid"), "set_curvedir.startid")
        _require_id(op.get("endid"), "set_curvedir.endid")
        if "target_tag" in op:
            if not isinstance(op.get("target_tag"), str) or op.get("target_tag") not in {"tie", "slur"}:
                _err("set_curvedir.target_tag must be 'tie' or 'slur'")
    elif "target_tag" in op:
        _err("set_curvedir.target_tag is only valid with startid+endid")
    if "curvedir" not in op:
        _err("set_curvedir.curvedir is required")
    if op.get("curvedir") is not None:
        if not isinstance(op.get("curvedir"), str) or op.get("curvedir") not in VALID_CURVEDIR:
            _err("set_curvedir.curvedir must be 'above', 'below', or None")


def _op_add_beam_span(op: dict[str, Any]) -> None:
    _check_keys(op, "add_beam_span", {
        "startid", "endid", "measure_id", "plist", "staff_n", "layer_n", "beam_span_id",
    })
    _require_id(op.get("startid"), "add_beam_span.startid")
    _require_id(op.get("endid"), "add_beam_span.endid")
    _optional_id(op, "measure_id", "add_beam_span.measure_id")
    if "plist" in op:
        _validate_plist(op.get("plist"), "add_beam_span.plist")
    _optional_staff(op, "staff_n", "add_beam_span")
    _optional_layer(op, "layer_n", "add_beam_span")
    if "beam_span_id" in op:
        _require_id(op.get("beam_span_id"), "add_beam_span.beam_span_id", allow_hash=False)


def _op_remove_beam_span(op: dict[str, Any]) -> None:
    _check_keys(op, "remove_beam_span", {"beam_span_id", "startid", "endid"})
    _xor(op, "remove_beam_span", [("beam_span_id",), ("startid", "endid")])
    if "beam_span_id" in op:
        _require_id(op.get("beam_span_id"), "remove_beam_span.beam_span_id")
    if "startid" in op:
        _require_id(op.get("startid"), "remove_beam_span.startid")
    if "endid" in op:
        _require_id(op.get("endid"), "remove_beam_span.endid")


def _measure_local(value: Any, label: str) -> None:
    if type(value) is bool or type(value) not in (str, int) or value == "":
        _err(f"{label} must be a non-empty string or int, not bool")
    if type(value) is int and value < 1:
        _err(f"{label} integer must be > 0")
    if isinstance(value, str) and not value.strip():
        _err(f"{label} must be a non-empty string")


def _op_add_cross_page_tie(op: dict[str, Any]) -> None:
    _check_keys(op, "add_cross_page_tie", {
        "from_page", "to_page", "startid", "endid", "staff", "curvedir", "id",
        "from_measure_local", "to_measure_local", "note",
    })
    from_page = _require_page_int(op.get("from_page"), "add_cross_page_tie.from_page")
    to_page = _require_page_int(op.get("to_page"), "add_cross_page_tie.to_page")
    if not from_page < to_page:
        _err("add_cross_page_tie requires from_page < to_page")
    _require_id(op.get("startid"), "add_cross_page_tie.startid")
    _require_id(op.get("endid"), "add_cross_page_tie.endid")
    if "staff" in op:
        _require_staff(op.get("staff"), "add_cross_page_tie.staff")
    if "curvedir" in op:
        if not isinstance(op.get("curvedir"), str) or op.get("curvedir") not in VALID_CURVEDIR:
            _err("add_cross_page_tie.curvedir must be 'above' or 'below'")
    if "id" in op:
        _require_id(op.get("id"), "add_cross_page_tie.id", allow_hash=False)
    for key in ("from_measure_local", "to_measure_local"):
        if key in op:
            _measure_local(op.get(key), f"add_cross_page_tie.{key}")
    if "note" in op and not isinstance(op.get("note"), str):
        _err("add_cross_page_tie.note must be a string")


_VALIDATORS = {
    "set_pitch": _op_set_pitch,
    "set_dur": _op_set_dur,
    "set_accid": _op_set_accid,
    "add_tie": _op_add_tie,
    "remove_tie": _op_remove_tie,
    "add_slur": _op_add_slur,
    "remove_slur": _op_remove_slur,
    "add_dir": _op_add_dir,
    "insert_breve_rest": _op_insert_breve_rest,
    "remove_space": _op_remove_space,
    "replace_with_mrest": _op_replace_with_mrest,
    "set_clef": _op_set_clef,
    "move_note_layer": _op_move_note_layer,
    "delete_event": _op_delete_event,
    "set_barline": _op_set_barline,
    "set_meter": _op_set_meter,
    "add_fermata": _op_add_fermata,
    "add_editorial_annot": _op_add_editorial_annot,
    "remove_editorial_annot": _op_remove_editorial_annot,
    "update_editorial_annot": _op_update_editorial_annot,
    "set_cross_staff": _op_set_cross_staff,
    "replace_layer_dsl": _op_replace_layer_dsl,
    "replace_measure_dsl": _op_replace_measure_dsl,
    "set_breaksec": _op_set_breaksec,
    "set_tuplet_visibility": _op_set_tuplet_visibility,
    "set_curvedir": _op_set_curvedir,
    "add_beam_span": _op_add_beam_span,
    "remove_beam_span": _op_remove_beam_span,
    "add_cross_page_tie": _op_add_cross_page_tie,
}


def _meta(
    name: str,
    *,
    scope: str,
    stages: frozenset[str],
    canonical: tuple[str, ...],
    aliases: tuple[tuple[str, ...], ...] = (),
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
    description: str,
    example: dict[str, Any],
) -> dict[str, Any]:
    return {
        "name": name,
        "scope": scope,
        "stages": stages,
        "canonical_fields": canonical,
        "legacy_alias_groups": aliases,
        "required": required,
        "optional": optional,
        "description": description,
        "example": example,
    }


OPS: dict[str, dict[str, Any]] = {
    "set_pitch": _meta("set_pitch", scope="both", stages=PAGE_STAGES, canonical=("note_id", "pname", "oct", "accid"), required=("note_id", "pname", "oct"), optional=("accid",), description="Set pitch (and optional written accidental) on a note.", example={"op": "set_pitch", "note_id": "n1", "pname": "f", "oct": 4}),
    "set_dur": _meta("set_dur", scope="both", stages=PAGE_STAGES, canonical=("event_id", "dur", "dots"), aliases=(("event_id", "note_id"),), required=("dur",), optional=("event_id", "note_id", "dots"), description="Set duration (and optional dots) on a timed event.", example={"op": "set_dur", "event_id": "n1", "dur": "2", "dots": 0}),
    "set_accid": _meta("set_accid", scope="both", stages=PAGE_STAGES, canonical=("note_id", "accid", "accid_ges"), required=("note_id",), optional=("accid", "accid_ges"), description="Set or clear a written accidental.", example={"op": "set_accid", "note_id": "n1", "accid": "s"}),
    "add_tie": _meta("add_tie", scope="both", stages=PAGE_STAGES, canonical=("startid", "endid", "measure_id", "curvedir"), required=("startid", "endid"), optional=("measure_id", "curvedir"), description="Add a tie between two notes.", example={"op": "add_tie", "startid": "n1", "endid": "n2"}),
    "remove_tie": _meta("remove_tie", scope="both", stages=PAGE_STAGES, canonical=("tie_id",), aliases=(("tie_id",), ("startid", "endid")), required=(), optional=("tie_id", "startid", "endid"), description="Remove a tie by id or by endpoints.", example={"op": "remove_tie", "tie_id": "t1"}),
    "add_slur": _meta("add_slur", scope="both", stages=PAGE_STAGES, canonical=("startid", "endid", "measure_id", "staff_n", "curvedir"), required=("startid", "endid"), optional=("measure_id", "staff_n", "curvedir"), description="Add a slur between two events.", example={"op": "add_slur", "startid": "n1", "endid": "n2", "staff_n": "1", "curvedir": "above"}),
    "remove_slur": _meta("remove_slur", scope="both", stages=PAGE_STAGES, canonical=("slur_id",), required=("slur_id",), description="Remove a slur by xml:id.", example={"op": "remove_slur", "slur_id": "sl1"}),
    "add_dir": _meta("add_dir", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_n", "tstamp", "place", "text"), required=("measure_id", "text"), optional=("staff_n", "tstamp", "place"), description="Add a directive/heading in a measure.", example={"op": "add_dir", "measure_id": "m1", "staff_n": "1", "tstamp": "1", "place": "above", "text": "Imitatio Violistica."}),
    "insert_breve_rest": _meta("insert_breve_rest", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_n", "layer_n", "position", "before_id", "after_id"), required=("measure_id",), optional=("staff_n", "layer_n", "position", "before_id", "after_id"), description="Insert a breve rest into a layer.", example={"op": "insert_breve_rest", "measure_id": "m1", "staff_n": "1", "layer_n": "1", "position": "start"}),
    "remove_space": _meta("remove_space", scope="both", stages=PAGE_STAGES, canonical=("space_id",), aliases=(("space_id",), ("measure_id",)), required=(), optional=("space_id", "measure_id", "staff_n", "layer_n"), description="Remove a space element, or all spaces in a measure.", example={"op": "remove_space", "space_id": "sp1"}),
    "replace_with_mrest": _meta("replace_with_mrest", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_n"), required=("measure_id", "staff_n"), description="Replace a staff's contents with a whole-bar mRest.", example={"op": "replace_with_mrest", "measure_id": "m1", "staff_n": "2"}),
    "set_clef": _meta("set_clef", scope="both", stages=PAGE_STAGES, canonical=("shape", "line", "staff_n", "target", "measure_id", "layer_n", "position", "before_id", "after_id"), required=("shape", "line", "staff_n"), optional=("target", "measure_id", "layer_n", "position", "before_id", "after_id"), description="Set a scoreDef or mid-measure clef.", example={"op": "set_clef", "measure_id": "m1", "staff_n": "2", "layer_n": "1", "shape": "C", "line": "3", "position": "end"}),
    "move_note_layer": _meta("move_note_layer", scope="both", stages=PAGE_STAGES, canonical=("event_id", "target_staff_n", "target_layer_n", "before_id", "after_id", "position"), aliases=(("event_id", "note_id"),), required=("target_layer_n",), optional=("event_id", "note_id", "target_staff_n", "before_id", "after_id", "position"), description="Move a layer event to another layer.", example={"op": "move_note_layer", "event_id": "n1", "target_layer_n": "2"}),
    "delete_event": _meta("delete_event", scope="both", stages=PAGE_STAGES, canonical=("event_id",), required=("event_id",), description="Delete an event and clean dangling controls.", example={"op": "delete_event", "event_id": "artic1"}),
    "set_barline": _meta("set_barline", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "right", "left"), required=("measure_id",), optional=("right", "left"), description="Set left/right barlines on a measure.", example={"op": "set_barline", "measure_id": "m1", "right": "dbl"}),
    "set_meter": _meta("set_meter", scope="both", stages=PAGE_STAGES, canonical=("count", "unit", "sym", "measure_id"), required=("count", "unit"), optional=("sym", "measure_id"), description="Set opening or mid-score meter.", example={"op": "set_meter", "count": "4", "unit": "2", "sym": "cut"}),
    "add_fermata": _meta("add_fermata", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_n", "startid"), required=("measure_id", "startid"), optional=("staff_n",), description="Add a fermata anchored to an event.", example={"op": "add_fermata", "measure_id": "m1", "staff_n": "1", "startid": "n1"}),
    "add_editorial_annot": _meta("add_editorial_annot", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "label", "plist", "text", "annot_id", "resp", "source"), required=("measure_id", "plist", "text"), optional=("label", "annot_id", "resp", "source"), description="Add an editorial annotation.", example={"op": "add_editorial_annot", "measure_id": "m1", "label": "encoding-note", "plist": ["n1"], "text": "Restored sharp."}),
    "remove_editorial_annot": _meta("remove_editorial_annot", scope="both", stages=PAGE_STAGES, canonical=("annot_id",), required=("annot_id",), description="Remove an editorial annotation.", example={"op": "remove_editorial_annot", "annot_id": "annot1"}),
    "update_editorial_annot": _meta("update_editorial_annot", scope="both", stages=PAGE_STAGES, canonical=("annot_id", "text", "resp", "plist", "label", "source"), required=("annot_id",), optional=("text", "resp", "plist", "label", "source"), description="Update fields of an editorial annotation.", example={"op": "update_editorial_annot", "annot_id": "annot1", "text": "Corrected reading."}),
    "set_cross_staff": _meta("set_cross_staff", scope="both", stages=PAGE_STAGES, canonical=("event_ids", "staff_n", "stem_dir", "ploc", "oloc"), aliases=(("event_ids",), ("event_id",), ("note_id",)), required=(), optional=("event_ids", "event_id", "note_id", "staff_n", "stem_dir", "ploc", "oloc"), description="Mark events as cross-staff and optionally set stem/rest placement.", example={"op": "set_cross_staff", "event_ids": ["n1", "n2"], "staff_n": "2", "stem_dir": "up"}),
    "replace_layer_dsl": _meta("replace_layer_dsl", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_n", "layer_n", "dsl", "allow_drop_controls"), required=("measure_id", "dsl"), optional=("staff_n", "layer_n", "allow_drop_controls"), description="Rewrite one layer from Voice DSL.", example={"op": "replace_layer_dsl", "measure_id": "m1", "staff_n": "1", "layer_n": "2", "dsl": "d4:1"}),
    "replace_measure_dsl": _meta("replace_measure_dsl", scope="both", stages=PAGE_STAGES, canonical=("measure_id", "staff_dsl", "right", "left", "metcon", "allow_drop_controls"), required=("measure_id", "staff_dsl"), optional=("right", "left", "metcon", "allow_drop_controls"), description="Rewrite a whole measure from per-staff Voice DSL.", example={"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}}),
    "set_breaksec": _meta("set_breaksec", scope="both", stages=PAGE_STAGES, canonical=("event_id", "breaksec"), aliases=(("event_id", "note_id"),), required=("breaksec",), optional=("event_id", "note_id"), description="Set or clear @breaksec on a beamed note or chord.", example={"op": "set_breaksec", "event_id": "n1", "breaksec": 1}),
    "set_tuplet_visibility": _meta("set_tuplet_visibility", scope="both", stages=PAGE_STAGES, canonical=("tuplet_id", "num_visible", "bracket_visible", "num_place", "bracket_place", "num_format"), required=("tuplet_id",), optional=("num_visible", "bracket_visible", "num_place", "bracket_place", "num_format"), description="Set or clear tuplet presentation attributes.", example={"op": "set_tuplet_visibility", "tuplet_id": "tup1", "num_visible": False, "bracket_visible": False}),
    "set_curvedir": _meta("set_curvedir", scope="both", stages=PAGE_STAGES, canonical=("control_id", "curvedir"), aliases=(("control_id", "tie_id", "slur_id"), ("startid", "endid")), required=("curvedir",), optional=("control_id", "tie_id", "slur_id", "startid", "endid", "target_tag"), description="Set or clear @curvedir on a tie or slur.", example={"op": "set_curvedir", "control_id": "tie1", "curvedir": "above"}),
    "add_beam_span": _meta("add_beam_span", scope="both", stages=PAGE_STAGES, canonical=("startid", "endid", "measure_id", "plist", "staff_n", "layer_n", "beam_span_id"), required=("startid", "endid"), optional=("measure_id", "plist", "staff_n", "layer_n", "beam_span_id"), description="Add a cross-staff beamSpan control.", example={"op": "add_beam_span", "startid": "n1", "endid": "n2"}),
    "remove_beam_span": _meta("remove_beam_span", scope="both", stages=PAGE_STAGES, canonical=("beam_span_id",), aliases=(("beam_span_id",), ("startid", "endid")), required=(), optional=("beam_span_id", "startid", "endid"), description="Remove a beamSpan by id or endpoints.", example={"op": "remove_beam_span", "beam_span_id": "bs1"}),
    "add_cross_page_tie": _meta("add_cross_page_tie", scope="cross_page", stages=CROSS_PAGE_STAGES, canonical=("from_page", "to_page", "startid", "endid", "staff", "curvedir", "id", "from_measure_local", "to_measure_local", "note"), required=("from_page", "to_page", "startid", "endid"), optional=("staff", "curvedir", "id", "from_measure_local", "to_measure_local", "note"), description="Record or apply a tie across a page boundary.", example={"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": "n_end", "endid": "n_start"}),
}

CANONICAL_OPS = tuple(OPS)
KNOWN_PATCH_OPS = frozenset(OPS)


def ops_for(*, stage: str | None = None, scope: str | None = None) -> list[str]:
    names = []
    for name, meta in OPS.items():
        if stage is not None and stage not in meta["stages"]:
            continue
        if scope is not None:
            op_scope = meta["scope"]
            if scope == "page" and op_scope not in {"page", "both"}:
                continue
            if scope == "work" and op_scope not in {"work", "both", "cross_page"}:
                continue
            if scope == "cross_page" and op_scope != "cross_page":
                continue
            if scope == "both" and op_scope not in {"page", "work", "both", "cross_page"}:
                continue
        names.append(name)
    return names


def validate_op(op_spec: Any, *, stage: str | None = None, scope: str | None = None) -> dict[str, Any]:
    if not isinstance(op_spec, dict):
        _err(f"op must be an object, got {type(op_spec).__name__}")
    name = op_spec.get("op")
    if not isinstance(name, str) or not name:
        _err("op is missing or unknown")
    meta = OPS.get(name)
    if meta is None:
        _err(f"unknown op {name!r}")
    if stage is not None and stage not in meta["stages"]:
        _err(f"{name} is not allowed in stage {stage!r}")
    if scope is not None:
        allowed = ops_for(scope=scope)
        if name not in allowed:
            _err(f"{name} is not allowed in scope {scope!r}")
    _VALIDATORS[name](op_spec)
    return op_spec


def validate_ops(ops: Any, *, stage: str | None = None, scope: str | None = None) -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        _err("ops must be a list")
    for index, op in enumerate(ops):
        try:
            validate_op(op, stage=stage, scope=scope)
        except OpValidationError as exc:
            raise OpValidationError(f"ops[{index}]: {exc}") from exc
    return ops


_NULLABLE_FIELDS = {
    "set_pitch": {"accid"},
    "set_accid": {"accid", "accid_ges"},
    "set_dur": {"dots"},
    "set_barline": {"right", "left"},
    "replace_measure_dsl": {"right", "left", "metcon"},
    "set_meter": {"sym"},
    "update_editorial_annot": {"source"},
    "set_breaksec": {"breaksec"},
    "set_tuplet_visibility": {"num_visible", "bracket_visible", "num_place", "bracket_place", "num_format"},
    "set_curvedir": {"curvedir"},
    "set_cross_staff": {"stem_dir"},
}
_BARLINE_ENUM = ["single", "dbl", "end", "rptstart", "rptend", "rptboth", "invis", "dashed", "dotted", None, ""]
_ACCID_ENUM = ["s", "f", "n", "ss", "ff", "#", "##", "x", "b", "bb", None, ""]
_DUR_ENUM = sorted(VALID_DURS)
_PNAME_ENUM = sorted(VALID_PNAMES)


def _json_type_for_field(field: str, *, op_name: str | None = None, allow_null: bool = False) -> dict[str, Any]:
    nullable = allow_null or (op_name is not None and field in _NULLABLE_FIELDS.get(op_name, set()))
    schema: dict[str, Any]
    if field == "pname":
        schema = {"type": "string", "enum": _PNAME_ENUM + [p.upper() for p in _PNAME_ENUM]}
    elif field == "dur":
        schema = {"type": "string", "enum": _DUR_ENUM}
    elif field in {"oct", "oloc"}:
        schema = {"anyOf": [{"type": "integer", "minimum": 0, "maximum": 8}, {"type": "string", "pattern": "^[0-8]$"}]}
    elif field == "dots":
        schema = {"anyOf": [{"type": "integer", "minimum": 0, "maximum": 2}, {"type": "string", "enum": ["0", "1", "2", ""]}]}
    elif field in {"breaksec"}:
        schema = {"type": "integer", "minimum": 1}
    elif field in {"from_page", "to_page"}:
        schema = {"type": "integer", "minimum": 1}
    elif field in {"num_visible", "bracket_visible"}:
        schema = {"type": "boolean"}
    elif field == "allow_drop_controls":
        schema = {"anyOf": [
            {"type": "boolean"},
            {"type": "array", "minItems": 1, "items": {"type": "string", "enum": sorted(CONSERVATION_CATEGORIES)}},
        ]}
    elif field == "staff_dsl":
        schema = {"type": "object", "minProperties": 1}
    elif field == "event_ids":
        schema = {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}}
    elif field == "plist":
        schema = {"anyOf": [
            {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
            {"type": "string", "minLength": 1},
        ]}
    elif field in {"count", "unit"}:
        schema = {"anyOf": [{"type": "string", "pattern": "^[1-9][0-9]*$"}, {"type": "integer", "minimum": 1}]}
    elif field == "tstamp":
        schema = {"anyOf": [{"type": "string", "minLength": 1}, {"type": "number"}]}
    elif field in {"from_measure_local", "to_measure_local", "line"}:
        schema = {"anyOf": [{"type": "string", "minLength": 1}, {"type": "integer"}]}
    elif field == "curvedir":
        schema = {"type": "string", "enum": ["above", "below"]}
    elif field in {"accid", "accid_ges"}:
        schema = {"type": "string", "enum": [v for v in _ACCID_ENUM if v is not None]}
    elif field in {"right", "left"}:
        schema = {"type": "string", "enum": [v for v in _BARLINE_ENUM if v is not None]}
    elif field == "metcon":
        schema = {"type": "string", "enum": ["true", "false", ""]}
    elif field in {"num_place", "bracket_place", "place"}:
        schema = {"type": "string", "enum": ["above", "below"]}
    elif field == "num_format":
        schema = {"type": "string", "enum": ["count", "ratio"]}
    elif field == "target_tag":
        schema = {"type": "string", "enum": ["tie", "slur"]}
    elif field == "stem_dir":
        schema = {"type": "string", "enum": ["up", "down", ""]}
    elif field == "sym":
        schema = {"type": "string", "enum": ["cut", "common", ""]}
    elif field == "position":
        schema = {"type": "string", "enum": ["start", "end"]}
    elif field == "target":
        schema = {"type": "string", "enum": ["measure", "scoreDef"]}
    else:
        schema = {"type": "string", "minLength": 1}
    if nullable:
        return {"anyOf": [schema, {"type": "null"}]}
    return schema


def _alias_schema_constraints(alias_groups: tuple[tuple[str, ...], ...]) -> list[dict[str, Any]]:
    expanded: list[tuple[str, ...]] = []
    for group in alias_groups:
        if group == ("event_id", "note_id"):
            expanded.extend([("event_id",), ("note_id",)])
        elif group == ("control_id", "tie_id", "slur_id"):
            expanded.extend([("control_id",), ("tie_id",), ("slur_id",)])
        else:
            expanded.append(group)
    if not expanded:
        return []
    choices: list[dict[str, Any]] = []
    for idx, group in enumerate(expanded):
        forbidden = [key for other_i, other in enumerate(expanded) if other_i != idx for key in other]
        choice: dict[str, Any] = {"required": list(group)}
        if forbidden:
            choice["not"] = {"anyOf": [{"required": [key]} for key in dict.fromkeys(forbidden)]}
        choices.append(choice)
    return [{"oneOf": choices}]


def build_ops_json_schema(*, stage: str | None = None, scope: str | None = None, strict: bool = True) -> dict[str, Any]:
    names = ops_for(stage=stage, scope=scope)
    if not strict:
        return build_ops_workflow_schema(stage=stage or "stage3b", scope=scope)
    branches = []
    for name in names:
        meta = OPS[name]
        fields = list(dict.fromkeys([*meta["canonical_fields"], *meta["optional"], *[a for group in meta["legacy_alias_groups"] for a in group]]))
        properties: dict[str, Any] = {"op": {"const": name}}
        for field in fields:
            properties[field] = _json_type_for_field(field, op_name=name)
        required = ["op", *[key for key in meta["required"] if key in properties]]
        branch: dict[str, Any] = {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": required,
        }
        extra = _alias_schema_constraints(meta["legacy_alias_groups"])
        if name == "set_barline":
            extra.append({"anyOf": [{"required": ["right"]}, {"required": ["left"]}]})
        if name == "remove_space":
            extra.append({"not": {"allOf": [
                {"required": ["space_id"]},
                {"anyOf": [{"required": ["staff_n"]}, {"required": ["layer_n"]}]},
            ]}})
        if name == "set_curvedir":
            extra.append({"not": {"allOf": [
                {"anyOf": [{"required": ["control_id"]}, {"required": ["tie_id"]}, {"required": ["slur_id"]}]},
                {"required": ["target_tag"]},
            ]}})
        if name == "set_tuplet_visibility":
            extra.append({"anyOf": [{"required": [key]} for key in (
                "num_visible", "bracket_visible", "num_place", "bracket_place", "num_format",
            )]})
        if name == "update_editorial_annot":
            extra.append({"anyOf": [{"required": [key]} for key in ("text", "resp", "plist", "label", "source")]})
        if name == "set_cross_staff":
            extra.append({"anyOf": [
                {"required": ["staff_n"]}, {"required": ["stem_dir"]},
                {"required": ["ploc", "oloc"]},
            ]})
            extra.append({"dependentRequired": {"ploc": ["oloc"], "oloc": ["ploc"]}})
        if extra:
            branch["allOf"] = extra
        branches.append(branch)
    return {"type": "array", "items": {"oneOf": branches}}


def _strip_empty_enum_strings(schema: Any) -> Any:
    """Remove empty string values from JSON Schema enums (rejected by Gemini function schemas)."""
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for key, value in schema.items():
            if key == "enum" and isinstance(value, list):
                out[key] = [item for item in value if item != ""]
            else:
                out[key] = _strip_empty_enum_strings(value)
        return out
    if isinstance(schema, list):
        return [_strip_empty_enum_strings(item) for item in schema]
    return schema


def build_ops_workflow_schema(*, stage: str, scope: str | None = None) -> dict[str, Any]:
    names = ops_for(stage=stage, scope=scope)
    properties: dict[str, Any] = {"op": {"type": "string", "enum": names}}
    fields: list[str] = []
    for name in names:
        meta = OPS[name]
        fields.extend(meta["canonical_fields"])
        fields.extend(meta["optional"])
        for group in meta["legacy_alias_groups"]:
            fields.extend(group)
    nullable_fields = {key for keys in _NULLABLE_FIELDS.values() for key in keys}
    for field in dict.fromkeys(fields):
        schema = _strip_empty_enum_strings(_json_type_for_field(field))
        if field in nullable_fields:
            if "anyOf" in schema:
                schema = {"anyOf": [*schema["anyOf"], {"type": "null"}]}
            else:
                schema = dict(schema)
                types = schema.get("type")
                if isinstance(types, str):
                    schema["type"] = [types, "null"]
                    if "enum" in schema and None not in schema["enum"]:
                        schema["enum"] = [*schema["enum"], None]
                else:
                    schema = {"anyOf": [schema, {"type": "null"}]}
        properties[field] = schema
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": properties,
            "required": ["op"],
        },
    }


def render_ops_prompt_reference(*, stage: str) -> str:
    lines = ["ALLOWED PATCH OPERATIONS (canonical JSON; do not emit deprecated aliases):"]
    for index, name in enumerate(ops_for(stage=stage), start=1):
        meta = OPS[name]
        example = json_example(meta["example"])
        canon = ", ".join(meta["canonical_fields"]) or "(none)"
        lines.append(f"{index}. `{name}` — {meta['description']} Canonical fields: {canon}. Example: `{example}`")
    return "\n".join(lines)


def json_example(payload: dict[str, Any]) -> str:
    import json
    return json.dumps(payload, ensure_ascii=False, separators=(", ", ": "))
