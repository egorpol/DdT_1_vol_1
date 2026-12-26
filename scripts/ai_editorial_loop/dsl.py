"""Compact per-voice notation DSL parser, MEI 5.1 compiler, and reverse MEI serializer.

Designed for vision-assisted OMR repair of scrambled or dropped bars.

Syntax summary (one string per layer, or layers separated by ``//``):
  Note:       ``<pitch>:<dur>[dots][~][@fermata][:up|:down]``
              Pitch: ``[a-g](#|##|x|b|bb|n)?[0-8]`` (e.g. ``c#4:4``, ``bb3:2.``, ``a3:breve``)
              Optional leading ``~`` marks an incoming cross-bar tie (e.g. ``~d4:2``).
              Optional trailing ``~`` marks an outgoing tie (linked automatically if a
              matching same-pitch note follows in the same layer, else returned as open).
  Chord:      ``(<pitch>[~] <pitch>[~] ...):<dur>[dots][~][@fermata][:up|:down]``
              Example: ``(d4 f#4 a4):2.`` or ``(d4~ a4):2 (d4 g4):2``
  Rest:       ``r:<dur>[dots][@fermata]`` (e.g. ``r:breve``, ``r:4``, ``r:8.``)
  Whole rest: ``mRest[@fermata]``
  Space:      ``s:<dur>[dots]`` or ``mSpace``
  Beam:       ``[ <item> <item> ... ]`` (e.g. ``[c4:8 d4:8 e4:8 f4:8]``)
              Optional secondary beam break: ``|`` (breaksec=1) or ``|N`` between beamed notes/chords.
              Optional trailing modifiers after ``]``: ``@s<n>``, ``~``, ``@fermata`` in any order.
  Tuplet:     ``tuplet(3:2)[ <item> ... ]``
  Mid-bar clef: ``clef(G2)``, ``clef(F4)``, ``clef(C3)``, ``clef(C4)``, ``clef(C1)``
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Iterable

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"

VALID_DURS: dict[str, Fraction] = {
    "long": Fraction(16),
    "breve": Fraction(8),
    "1": Fraction(4),
    "2": Fraction(2),
    "4": Fraction(1),
    "8": Fraction(1, 2),
    "16": Fraction(1, 4),
    "32": Fraction(1, 8),
    "64": Fraction(1, 16),
}

ACCID_TO_MEI = {
    "#": "s",
    "s": "s",
    "##": "ss",
    "x": "ss",
    "b": "f",
    "f": "f",
    "bb": "ff",
    "n": "n",
}

MEI_TO_ACCID = {
    "s": "#",
    "ss": "x",
    "x": "x",
    "f": "b",
    "ff": "bb",
    "n": "n",
}

_PITCH_RE = re.compile(r"^(~)?([a-gA-G])(##|x|bb|#|b|n)?([0-8])(~)?$")
_NOTE_HEAD_RE = re.compile(
    r"^(~)?([a-gA-G])(##|x|bb|#|b|n)?([0-8]):(long|breve|64|32|16|8|4|2|1)(\.{0,2})(.*)$"
)
_REST_RE = re.compile(
    r"^([rs]):(long|breve|64|32|16|8|4|2|1)(\.{0,2})(.*)$"
)
_MREST_RE = re.compile(r"^(mRest|mSpace)(@fermata)?$")
_CLEF_RE = re.compile(r"^clef\(([GFC])([1-5])\)$")
_CHORD_SUFFIX_HEAD_RE = re.compile(
    r"^:(long|breve|64|32|16|8|4|2|1)(\.{0,2})(.*)$"
)
_TUPLET_RE = re.compile(r"^tuplet\((\d+):(\d+)\)$")
_CROSS_STAFF_PREFIX_RE = re.compile(r"^@s([1-9]\d*)")
_BREAKSEC_RE = re.compile(r"^\|([1-9]\d*)?$")
_GROUP_MOD_TOKEN_RE = re.compile(r"^(?:@s[1-9]\d*|~|@fermata)+$")


def _parse_event_modifiers(tail: str, tok: str) -> tuple[bool, bool, str | None, str | None]:
    """Parse trailing modifiers (~, @fermata, @s<n>, :up/:down) in any order without duplicates."""
    tie_out = False
    fermata = False
    stem_dir: str | None = None
    cross_staff: str | None = None
    rem = tail
    while rem:
        if rem.startswith("~"):
            if tie_out:
                raise DSLSyntaxError(f"Duplicate '~' modifier in DSL token: {tok!r}")
            tie_out = True
            rem = rem[1:]
        elif rem.startswith("@fermata"):
            if fermata:
                raise DSLSyntaxError(f"Duplicate '@fermata' modifier in DSL token: {tok!r}")
            fermata = True
            rem = rem[len("@fermata"):]
        elif (cs_m := _CROSS_STAFF_PREFIX_RE.match(rem)) is not None:
            if cross_staff is not None:
                raise DSLSyntaxError(f"Duplicate cross-staff modifier in DSL token: {tok!r}")
            cross_staff = cs_m.group(1)
            rem = rem[cs_m.end():]
        elif rem.startswith(":up"):
            if stem_dir is not None:
                raise DSLSyntaxError(f"Duplicate stem direction in DSL token: {tok!r}")
            stem_dir = "up"
            rem = rem[3:]
        elif rem.startswith(":down"):
            if stem_dir is not None:
                raise DSLSyntaxError(f"Duplicate stem direction in DSL token: {tok!r}")
            stem_dir = "down"
            rem = rem[5:]
        else:
            raise DSLSyntaxError(f"Unrecognized DSL token: {tok!r}")
    return tie_out, fermata, stem_dir, cross_staff


def _parse_rest_modifiers(tail: str, tok: str) -> tuple[bool, str | None]:
    """Parse trailing rest/space modifiers (@fermata, @s<n>) in any order without duplicates."""
    fermata = False
    cross_staff: str | None = None
    rem = tail
    while rem:
        if rem.startswith("@fermata"):
            if fermata:
                raise DSLSyntaxError(f"Duplicate '@fermata' modifier in DSL token: {tok!r}")
            fermata = True
            rem = rem[len("@fermata"):]
        elif (cs_m := _CROSS_STAFF_PREFIX_RE.match(rem)) is not None:
            if cross_staff is not None:
                raise DSLSyntaxError(f"Duplicate cross-staff modifier in DSL token: {tok!r}")
            cross_staff = cs_m.group(1)
            rem = rem[cs_m.end():]
        else:
            raise DSLSyntaxError(f"Unrecognized DSL token: {tok!r}")
    return fermata, cross_staff


class DSLSyntaxError(ValueError):
    """Raised when a compact notation DSL string cannot be parsed."""


_STAFF_KEY_RE = re.compile(r"^[1-9][0-9]*$")


def validate_staff_key(key: Any) -> str:
    """Require a canonical positive ASCII integer staff key such as ``\"1\"`` or ``\"2\"``."""
    if not isinstance(key, str) or not _STAFF_KEY_RE.fullmatch(key):
        raise DSLSyntaxError(
            f"Invalid staff key {key!r}; expected a canonical positive ASCII integer string "
            f"(e.g. '1', '2', '3', '4')"
        )
    return key


@dataclass
class NoteSpec:
    pname: str
    oct: int
    accid: str | None = None
    dur: str | None = None
    dots: int = 0
    tie_in: bool = False
    tie_out: bool = False
    fermata: bool = False
    stem_dir: str | None = None
    cross_staff: str | None = None
    breaksec: int | None = None


@dataclass
class ChordSpec:
    notes: list[NoteSpec]
    dur: str
    dots: int = 0
    tie_out: bool = False
    fermata: bool = False
    stem_dir: str | None = None
    cross_staff: str | None = None
    breaksec: int | None = None


@dataclass
class RestSpec:
    kind: str  # "rest" | "space" | "mRest" | "mSpace"
    dur: str | None = None
    dots: int = 0
    fermata: bool = False
    cross_staff: str | None = None


@dataclass
class ClefSpec:
    shape: str
    line: str


@dataclass
class BeamSpec:
    items: list[Any]


@dataclass
class TupletSpec:
    num: int
    numbase: int
    items: list[Any]


@dataclass
class CompileResult:
    measure: ET.Element
    open_ties_out: list[dict[str, Any]] = field(default_factory=list)
    open_ties_in: list[dict[str, Any]] = field(default_factory=list)
    layer_durations: dict[tuple[str, str], Fraction | None] = field(default_factory=dict)


def _tokenize(text: str) -> list[str]:
    """Split DSL text into atomic tokens while preserving chord/beam/tuplet grouping."""
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace() or ch == ",":
            i += 1
            continue
        if ch in "[]":
            tokens.append(ch)
            i += 1
            continue
        if ch == "|":
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            tokens.append(text[i:j])
            i = j
            continue
        if ch == "(" or (ch == "~" and i + 1 < n and text[i + 1] == "("):
            # Chord (optionally prefixed with '~' for incoming cross-bar tie):
            # read up to matching ')' plus immediate suffix (:dur...).
            open_pos = i if ch == "(" else i + 1
            end = text.find(")", open_pos + 1)
            if end < 0:
                raise DSLSyntaxError(f"Unclosed '(' in DSL: {text!r}")
            j = end + 1
            while j < n and not text[j].isspace() and text[j] not in "[](),|":
                j += 1
            tokens.append(text[i:j])
            i = j
            continue
        # Ordinary token (may include clef(...) or tuplet(3:2))
        j = i
        while j < n and not text[j].isspace() and text[j] not in "[],|":
            if text[j] == "(":
                close = text.find(")", j + 1)
                if close < 0:
                    raise DSLSyntaxError(f"Unclosed '(' in token starting at {text[i:]!r}")
                j = close + 1
            else:
                j += 1
        tokens.append(text[i:j])
        i = j
    return tokens


def _parse_single_token(tok: str) -> Any:
    if tok.startswith("(") or tok.startswith("~("):
        chord_tie_in = tok.startswith("~(")
        body_tok = tok[1:] if chord_tie_in else tok
        close = body_tok.find(")")
        if close < 0:
            raise DSLSyntaxError(f"Malformed chord token: {tok!r}")
        inner = body_tok[1:close].strip()
        suffix = body_tok[close + 1:]
        if not inner:
            raise DSLSyntaxError(f"Empty chord: {tok!r}")
        sm = _CHORD_SUFFIX_HEAD_RE.fullmatch(suffix)
        if not sm:
            raise DSLSyntaxError(f"Chord requires duration suffix ':dur': {tok!r}")
        dur, dots_s, mod_tail = sm.groups()
        chord_tie_out, fermata, stem_dir, cross_staff = _parse_event_modifiers(mod_tail, tok)
        notes: list[NoteSpec] = []
        for ptok in inner.split():
            pm = _PITCH_RE.fullmatch(ptok)
            if not pm:
                raise DSLSyntaxError(f"Invalid pitch {ptok!r} in chord {tok!r}")
            t_in, letter, acc, oct_s, t_out = pm.groups()
            notes.append(
                NoteSpec(
                    pname=letter.lower(),
                    oct=int(oct_s),
                    accid=ACCID_TO_MEI[acc] if acc else None,
                    tie_in=bool(t_in or chord_tie_in),
                    tie_out=bool(t_out or chord_tie_out),
                )
            )
        return ChordSpec(
            notes=notes,
            dur=dur,
            dots=len(dots_s),
            tie_out=bool(chord_tie_out),
            fermata=bool(fermata),
            stem_dir=stem_dir,
            cross_staff=cross_staff,
        )

    cm = _CLEF_RE.fullmatch(tok)
    if cm:
        return ClefSpec(shape=cm.group(1), line=cm.group(2))

    mm = _MREST_RE.fullmatch(tok)
    if mm:
        return RestSpec(kind=mm.group(1), fermata=bool(mm.group(2)))

    rm = _REST_RE.fullmatch(tok)
    if rm:
        kind_char, dur, dots_s, mod_tail = rm.groups()
        fermata, cross_staff = _parse_rest_modifiers(mod_tail, tok)
        return RestSpec(
            kind="rest" if kind_char == "r" else "space",
            dur=dur,
            dots=len(dots_s),
            fermata=bool(fermata),
            cross_staff=cross_staff,
        )

    nm = _NOTE_HEAD_RE.fullmatch(tok)
    if nm:
        t_in, letter, acc, oct_s, dur, dots_s, mod_tail = nm.groups()
        t_out, fermata, stem_dir, cross_staff = _parse_event_modifiers(mod_tail, tok)
        return NoteSpec(
            pname=letter.lower(),
            oct=int(oct_s),
            accid=ACCID_TO_MEI[acc] if acc else None,
            dur=dur,
            dots=len(dots_s),
            tie_in=bool(t_in),
            tie_out=bool(t_out),
            fermata=bool(fermata),
            stem_dir=stem_dir,
            cross_staff=cross_staff,
        )

    raise DSLSyntaxError(f"Unrecognized DSL token: {tok!r}")


def parse_layer_dsl(text: str) -> list[Any]:
    """Parse one layer's DSL string into structured AST nodes."""
    text = text.strip()
    if not text:
        return []
    tokens = _tokenize(text)
    items, pos = _parse_sequence(tokens, 0, stop_bracket=False, in_beam=False)
    if pos != len(tokens):
        raise DSLSyntaxError(f"Unexpected trailing token {tokens[pos]!r} in {text!r}")
    return items


def _mark_trailing_tie(node: Any) -> None:
    if isinstance(node, NoteSpec):
        node.tie_out = True
    elif isinstance(node, ChordSpec):
        node.tie_out = True
        for n in node.notes:
            n.tie_out = True
    elif isinstance(node, (BeamSpec, TupletSpec)):
        for sub in reversed(node.items):
            if isinstance(sub, (NoteSpec, ChordSpec, BeamSpec, TupletSpec)):
                _mark_trailing_tie(sub)
                return
        raise DSLSyntaxError("Trailing '~' cannot attach to an empty/non-pitched group")
    else:
        raise DSLSyntaxError(f"Trailing '~' cannot attach to {type(node).__name__}")


def _mark_trailing_fermata(node: Any) -> None:
    if isinstance(node, (NoteSpec, ChordSpec, RestSpec)):
        node.fermata = True
    elif isinstance(node, (BeamSpec, TupletSpec)):
        for sub in reversed(node.items):
            if isinstance(sub, (NoteSpec, ChordSpec, RestSpec, BeamSpec, TupletSpec)):
                _mark_trailing_fermata(sub)
                return
        raise DSLSyntaxError("Trailing '@fermata' cannot attach to an empty group")
    else:
        raise DSLSyntaxError(f"Trailing '@fermata' cannot attach to {type(node).__name__}")


def _distribute_cross_staff(node: Any, staff_n: str) -> None:
    if isinstance(node, (NoteSpec, ChordSpec, RestSpec)):
        if node.cross_staff is None:
            node.cross_staff = staff_n
        return
    if isinstance(node, (BeamSpec, TupletSpec)):
        for child in node.items:
            _distribute_cross_staff(child, staff_n)


def _trailing_pitched(node: Any) -> NoteSpec | ChordSpec | None:
    if isinstance(node, (NoteSpec, ChordSpec)):
        return node
    if isinstance(node, (BeamSpec, TupletSpec)):
        for sub in reversed(node.items):
            found = _trailing_pitched(sub)
            if found is not None:
                return found
        return None
    return None


def _final_timed_child(node: Any) -> Any:
    if isinstance(node, (NoteSpec, ChordSpec, RestSpec)):
        return node
    if isinstance(node, (BeamSpec, TupletSpec)):
        for sub in reversed(node.items):
            if isinstance(sub, ClefSpec):
                continue
            found = _final_timed_child(sub)
            return found if found is not None else sub
        return None
    return None


def _modifier_flags(node: Any) -> tuple[bool, bool, bool]:
    tie = False
    fermata = False
    staff = False
    target = node if isinstance(node, (NoteSpec, ChordSpec, RestSpec)) else _final_timed_child(node)
    if isinstance(target, (NoteSpec, ChordSpec)):
        tie = bool(target.tie_out)
        fermata = bool(target.fermata)
        staff = target.cross_staff is not None
    elif isinstance(target, RestSpec):
        fermata = bool(target.fermata)
        staff = target.cross_staff is not None
    return tie, fermata, staff


def _apply_group_modifiers(
    node: Any,
    tok: str,
    *,
    seen_tie: bool = False,
    seen_fermata: bool = False,
    seen_staff: bool = False,
) -> tuple[bool, bool, bool]:
    rem = tok
    already_tie, already_ferm, already_staff = _modifier_flags(node)
    seen_tie = seen_tie or already_tie
    seen_fermata = seen_fermata or already_ferm
    if isinstance(node, (NoteSpec, ChordSpec, RestSpec)):
        seen_staff = seen_staff or already_staff
    while rem:
        if rem.startswith("~"):
            if seen_tie:
                raise DSLSyntaxError(f"Duplicate '~' modifier in DSL token: {tok!r}")
            _mark_trailing_tie(node)
            seen_tie = True
            rem = rem[1:]
        elif rem.startswith("@fermata"):
            if seen_fermata:
                raise DSLSyntaxError(f"Duplicate '@fermata' modifier in DSL token: {tok!r}")
            _mark_trailing_fermata(node)
            seen_fermata = True
            rem = rem[len("@fermata"):]
        elif (cs_m := _CROSS_STAFF_PREFIX_RE.match(rem)) is not None:
            if seen_staff:
                raise DSLSyntaxError(f"Duplicate cross-staff modifier in DSL token: {tok!r}")
            if not isinstance(node, (BeamSpec, TupletSpec, NoteSpec, ChordSpec, RestSpec)):
                raise DSLSyntaxError(f"Cross-staff modifier cannot attach to {type(node).__name__}")
            _distribute_cross_staff(node, cs_m.group(1))
            seen_staff = True
            rem = rem[cs_m.end():]
        else:
            raise DSLSyntaxError(f"Unrecognized DSL token: {tok!r}")
    return seen_tie, seen_fermata, seen_staff


def _apply_group_modifier_run(node: Any, tokens: list[str], pos: int) -> int:
    seen_tie = seen_fermata = seen_staff = False
    while pos < len(tokens) and _GROUP_MOD_TOKEN_RE.fullmatch(tokens[pos]):
        seen_tie, seen_fermata, seen_staff = _apply_group_modifiers(
            node, tokens[pos], seen_tie=seen_tie, seen_fermata=seen_fermata, seen_staff=seen_staff,
        )
        pos += 1
    return pos


def _attach_breaksec(items: list[Any], tok: str, *, in_beam: bool) -> None:
    match = _BREAKSEC_RE.fullmatch(tok)
    if match is None:
        raise DSLSyntaxError(f"Invalid breaksec token {tok!r}")
    if not in_beam:
        raise DSLSyntaxError(f"Break token {tok!r} is only allowed inside a beam '[ ... ]'")
    if not items:
        raise DSLSyntaxError(f"Break token {tok!r} cannot appear at the start of a beam")
    prev = items[-1]
    if isinstance(prev, (NoteSpec, ChordSpec)):
        target = prev
    else:
        final = _final_timed_child(prev)
        if isinstance(final, RestSpec):
            raise DSLSyntaxError(f"Break token {tok!r} cannot follow a rest")
        target = final if isinstance(final, (NoteSpec, ChordSpec)) else None
    if target is None:
        raise DSLSyntaxError(f"Break token {tok!r} must follow a note or chord, not {type(prev).__name__}")
    if target.breaksec is not None:
        raise DSLSyntaxError(f"Consecutive break tokens after {prev!r}")
    target.breaksec = int(match.group(1) or "1")


def _parse_sequence(
    tokens: list[str],
    pos: int,
    *,
    stop_bracket: bool,
    in_beam: bool,
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while pos < len(tokens):
        tok = tokens[pos]
        if tok == "]":
            if stop_bracket:
                last_timed = next((it for it in reversed(items) if not isinstance(it, ClefSpec)), None)
                trailing = _trailing_pitched(last_timed) if last_timed is not None else None
                if trailing is not None and trailing.breaksec is not None:
                    raise DSLSyntaxError("Break token cannot appear at the end of a beam")
                return items, pos + 1
            raise DSLSyntaxError("Unexpected ']' without matching '['")
        if tok.startswith("|"):
            _attach_breaksec(items, tok, in_beam=in_beam)
            pos += 1
            if pos >= len(tokens) or tokens[pos] == "]":
                raise DSLSyntaxError("Break token cannot appear at the end of a beam")
            if tokens[pos].startswith("|"):
                raise DSLSyntaxError("Consecutive break tokens '| |' are not allowed")
            continue
        if tok in ("~", "@fermata", "~@fermata", "@fermata~") or (
            items and _GROUP_MOD_TOKEN_RE.fullmatch(tok) and isinstance(items[-1], (BeamSpec, TupletSpec, NoteSpec, ChordSpec, RestSpec))
            and (tok.startswith("@s") or "@s" in tok)
        ):
            if not items:
                raise DSLSyntaxError(f"Standalone {tok!r} without a preceding note/chord/beam")
            pos = _apply_group_modifier_run(items[-1], tokens, pos)
            continue
        if tok == "[":
            sub, pos = _parse_sequence(tokens, pos + 1, stop_bracket=True, in_beam=True)
            if not sub:
                raise DSLSyntaxError("Empty beam group '[]' is not allowed")
            beam = BeamSpec(items=sub)
            items.append(beam)
            pos = _apply_group_modifier_run(beam, tokens, pos)
            continue
        tm = _TUPLET_RE.fullmatch(tok)
        if tm:
            if pos + 1 >= len(tokens) or tokens[pos + 1] != "[":
                raise DSLSyntaxError(f"{tok} must be immediately followed by '[ ... ]'")
            sub, pos = _parse_sequence(tokens, pos + 2, stop_bracket=True, in_beam=in_beam)
            if not sub:
                raise DSLSyntaxError(f"Empty tuplet group in {tok}")
            num = int(tm.group(1))
            numbase = int(tm.group(2))
            if num <= 0 or numbase <= 0:
                raise DSLSyntaxError(f"Tuplet ratio must use positive integers, got {tok!r}")
            tup = TupletSpec(num=num, numbase=numbase, items=sub)
            items.append(tup)
            pos = _apply_group_modifier_run(tup, tokens, pos)
            continue
        items.append(_parse_single_token(tok))
        pos += 1
        if pos < len(tokens) and _GROUP_MOD_TOKEN_RE.fullmatch(tokens[pos]) and tokens[pos] not in (
            "~", "@fermata", "~@fermata", "@fermata~",
        ):
            # Standalone @s<n> after a note/rest/chord (rare; modifiers usually glued).
            pos = _apply_group_modifier_run(items[-1], tokens, pos)
    if stop_bracket:
        raise DSLSyntaxError("Unclosed '[' in DSL")
    return items, pos


def _dur_quarters(dur: str, dots: int) -> Fraction:
    base = VALID_DURS[dur]
    return base * (2 - Fraction(1, 2**dots))


def layer_duration_quarters(items: list[Any], *, meter_quarters: Fraction | None = None) -> Fraction | None:
    """Compute total written duration in quarter notes (None if empty, or meter_quarters for mRest/mSpace)."""
    if not items:
        return Fraction(0)
    total = Fraction(0)
    for item in items:
        if isinstance(item, NoteSpec):
            assert item.dur is not None
            total += _dur_quarters(item.dur, item.dots)
        elif isinstance(item, ChordSpec):
            total += _dur_quarters(item.dur, item.dots)
        elif isinstance(item, RestSpec):
            if item.kind in ("mRest", "mSpace"):
                if meter_quarters is None:
                    return None
                total += meter_quarters
            else:
                assert item.dur is not None
                total += _dur_quarters(item.dur, item.dots)
        elif isinstance(item, BeamSpec):
            sub = layer_duration_quarters(item.items, meter_quarters=meter_quarters)
            if sub is None:
                return None
            total += sub
        elif isinstance(item, TupletSpec):
            sub = layer_duration_quarters(item.items, meter_quarters=meter_quarters)
            if sub is None:
                return None
            total += sub * Fraction(item.numbase, item.num)
        elif isinstance(item, ClefSpec):
            continue
    return total


class _IdAllocator:
    def __init__(self, prefix: str, existing_ids: set[str] | None = None):
        self.prefix = re.sub(r"[^A-Za-z0-9_.-]", "_", prefix)
        if not self.prefix or not re.match(r"^[A-Za-z_]", self.prefix):
            self.prefix = "e_" + self.prefix
        self.used = set(existing_ids or ())
        self.counters: dict[str, int] = {}

    def next_id(self, kind: str) -> str:
        idx = self.counters.get(kind, 0) + 1
        while True:
            cand = f"{self.prefix}_{kind}{idx}"
            if cand not in self.used:
                self.counters[kind] = idx
                self.used.add(cand)
                return cand
            idx += 1


def _emit_items(
    parent: ET.Element,
    items: list[Any],
    *,
    staff_n: str,
    layer_n: str,
    alloc: _IdAllocator,
    controls: list[ET.Element],
    pending_ties: dict[tuple[str, int], str],
    open_ties_in: list[dict[str, Any]],
) -> None:
    for item in items:
        if isinstance(item, BeamSpec):
            beam = ET.SubElement(parent, f"{MEI}beam", {XML_ID: alloc.next_id("b")})
            _emit_items(
                beam,
                item.items,
                staff_n=staff_n,
                layer_n=layer_n,
                alloc=alloc,
                controls=controls,
                pending_ties=pending_ties,
                open_ties_in=open_ties_in,
            )
        elif isinstance(item, TupletSpec):
            tup = ET.SubElement(
                parent,
                f"{MEI}tuplet",
                {
                    XML_ID: alloc.next_id("tup"),
                    "num": str(item.num),
                    "numbase": str(item.numbase),
                },
            )
            _emit_items(
                tup,
                item.items,
                staff_n=staff_n,
                layer_n=layer_n,
                alloc=alloc,
                controls=controls,
                pending_ties=pending_ties,
                open_ties_in=open_ties_in,
            )
        elif isinstance(item, ClefSpec):
            ET.SubElement(
                parent,
                f"{MEI}clef",
                {XML_ID: alloc.next_id("cl"), "shape": item.shape, "line": item.line},
            )
        elif isinstance(item, RestSpec):
            tag_name = item.kind
            attrs: dict[str, str] = {XML_ID: alloc.next_id("r" if "Rest" in tag_name or tag_name == "rest" else "sp")}
            if item.dur is not None:
                attrs["dur"] = item.dur
            if item.dots:
                attrs["dots"] = str(item.dots)
            if item.cross_staff:
                attrs["staff"] = item.cross_staff
            el = ET.SubElement(parent, f"{MEI}{tag_name}", attrs)
            if item.fermata:
                controls.append(
                    ET.Element(
                        f"{MEI}fermata",
                        {XML_ID: alloc.next_id("fm"), "staff": staff_n, "startid": f"#{attrs[XML_ID]}"},
                    )
                )
        elif isinstance(item, NoteSpec):
            nid = alloc.next_id("n")
            attrs = {
                XML_ID: nid,
                "dur": item.dur or "4",
                "oct": str(item.oct),
                "pname": item.pname,
            }
            if item.dots:
                attrs["dots"] = str(item.dots)
            if item.cross_staff:
                attrs["staff"] = item.cross_staff
            if item.stem_dir:
                attrs["stem.dir"] = item.stem_dir
            if item.breaksec is not None:
                attrs["breaksec"] = str(item.breaksec)
            note_el = ET.SubElement(parent, f"{MEI}note", attrs)
            if item.accid:
                ET.SubElement(note_el, f"{MEI}accid", {XML_ID: alloc.next_id("a"), "accid": item.accid})
            pitch_key = (item.pname, item.oct)
            if pitch_key in pending_ties:
                prev_id = pending_ties.pop(pitch_key)
                controls.append(
                    ET.Element(
                        f"{MEI}tie",
                        {XML_ID: alloc.next_id("t"), "startid": f"#{prev_id}", "endid": f"#{nid}"},
                    )
                )
            elif item.tie_in:
                open_ties_in.append({
                    "staff": staff_n,
                    "layer": layer_n,
                    "pname": item.pname,
                    "oct": item.oct,
                    "note_id": nid,
                })
            if item.tie_out:
                pending_ties[pitch_key] = nid
            if item.fermata:
                controls.append(
                    ET.Element(
                        f"{MEI}fermata",
                        {XML_ID: alloc.next_id("fm"), "staff": staff_n, "startid": f"#{nid}"},
                    )
                )
        elif isinstance(item, ChordSpec):
            cid = alloc.next_id("ch")
            cattrs: dict[str, str] = {XML_ID: cid, "dur": item.dur}
            if item.dots:
                cattrs["dots"] = str(item.dots)
            if item.cross_staff:
                cattrs["staff"] = item.cross_staff
            if item.stem_dir:
                cattrs["stem.dir"] = item.stem_dir
            if item.breaksec is not None:
                cattrs["breaksec"] = str(item.breaksec)
            chord_el = ET.SubElement(parent, f"{MEI}chord", cattrs)
            next_pending: dict[tuple[str, int], str] = {}
            for member in item.notes:
                nid = alloc.next_id("n")
                note_el = ET.SubElement(
                    chord_el,
                    f"{MEI}note",
                    {XML_ID: nid, "oct": str(member.oct), "pname": member.pname},
                )
                if member.accid:
                    ET.SubElement(note_el, f"{MEI}accid", {XML_ID: alloc.next_id("a"), "accid": member.accid})
                pitch_key = (member.pname, member.oct)
                if pitch_key in pending_ties:
                    prev_id = pending_ties.pop(pitch_key)
                    controls.append(
                        ET.Element(
                            f"{MEI}tie",
                            {XML_ID: alloc.next_id("t"), "startid": f"#{prev_id}", "endid": f"#{nid}"},
                        )
                    )
                elif member.tie_in:
                    open_ties_in.append({
                        "staff": staff_n,
                        "layer": layer_n,
                        "pname": member.pname,
                        "oct": member.oct,
                        "note_id": nid,
                    })
                if member.tie_out:
                    next_pending[pitch_key] = nid
            pending_ties.update(next_pending)
            if item.fermata:
                controls.append(
                    ET.Element(
                        f"{MEI}fermata",
                        {XML_ID: alloc.next_id("fm"), "staff": staff_n, "startid": f"#{cid}"},
                    )
                )


def _normalize_layers_spec(spec: str | list[str]) -> list[str]:
    if isinstance(spec, str):
        if not spec.strip():
            raise DSLSyntaxError("Layer DSL string must be non-empty")
        parts = [p.strip() for p in spec.split("//")]
        layers = [p for p in parts if p]
        if not layers:
            raise DSLSyntaxError("Layer DSL string must contain at least one non-empty layer")
        return layers
    if not isinstance(spec, list) or not spec:
        raise DSLSyntaxError(f"Layer DSL must be a non-empty string or list of strings, got {spec!r}")
    layers: list[str] = []
    for item in spec:
        if not isinstance(item, str) or not item.strip():
            raise DSLSyntaxError(f"Each layer DSL entry must be a non-empty string, got {item!r}")
        layers.append(item.strip())
    return layers


def compile_layer_dsl(
    dsl_text: str,
    *,
    measure_id: str,
    staff_n: str,
    layer_n: str,
    existing_ids: set[str] | None = None,
    meter_quarters: Fraction | None = None,
) -> tuple[ET.Element, list[ET.Element], list[dict[str, Any]], list[dict[str, Any]], Fraction | None]:
    """Compile a single layer DSL string into a ``<layer>`` element + control elements."""
    validate_staff_key(staff_n)
    if not isinstance(dsl_text, str) or not dsl_text.strip():
        raise DSLSyntaxError(f"Layer DSL must be a non-empty string, got {dsl_text!r}")
    items = parse_layer_dsl(dsl_text)
    if not items:
        raise DSLSyntaxError(f"Empty DSL for measure {measure_id} staff {staff_n} layer {layer_n}")
    alloc = _IdAllocator(f"{measure_id}_s{staff_n}_l{layer_n}", existing_ids)
    layer_el = ET.Element(f"{MEI}layer", {XML_ID: alloc.next_id("ly"), "n": str(layer_n)})
    controls: list[ET.Element] = []
    pending_ties: dict[tuple[str, int], str] = {}
    open_ties_in: list[dict[str, Any]] = []
    _emit_items(
        layer_el,
        items,
        staff_n=str(staff_n),
        layer_n=str(layer_n),
        alloc=alloc,
        controls=controls,
        pending_ties=pending_ties,
        open_ties_in=open_ties_in,
    )
    open_ties_out = [
        {"staff": str(staff_n), "layer": str(layer_n), "pname": p, "oct": o, "note_id": nid}
        for (p, o), nid in pending_ties.items()
    ]
    if existing_ids is not None:
        existing_ids.update(alloc.used)
    dur_q = layer_duration_quarters(items, meter_quarters=meter_quarters)
    return layer_el, controls, open_ties_out, open_ties_in, dur_q


def _xml_event_quarters(el: ET.Element) -> Fraction:
    """Compute duration in quarter-notes of a direct child inside an MEI <layer>."""
    tag = el.tag.rsplit("}", 1)[-1]
    if tag in ("note", "rest", "space", "chord"):
        dur_val = VALID_DURS.get(el.get("dur") or "")
        if dur_val is None:
            return Fraction(0)
        dots_s = el.get("dots") or ""
        dots_n = int(dots_s) if dots_s.isdigit() else 0
        mult = Fraction(2) - Fraction(1, 2**dots_n)
        return dur_val * mult
    if tag == "beam":
        return sum((_xml_event_quarters(ch) for ch in el), Fraction(0))
    if tag == "tuplet":
        num = int(el.get("num") or "3")
        numbase = int(el.get("numbase") or "2")
        inner = sum((_xml_event_quarters(ch) for ch in el), Fraction(0))
        return inner * Fraction(numbase, num) if num else inner
    return Fraction(0)


def _clef_shape_line(clef: ET.Element, by_id: dict[str, ET.Element]) -> tuple[str, str] | None:
    if clef.get("shape") and clef.get("line"):
        return str(clef.get("shape")), str(clef.get("line"))
    target_id = (clef.get("sameas") or "").removeprefix("#")
    target = by_id.get(target_id)
    if target is not None and target.get("shape") and target.get("line"):
        return str(target.get("shape")), str(target.get("line"))
    return None


def _alloc_sameas_id(cid: str, ly_n: str, used_ids: set[str]) -> str:
    cand = f"{cid}_sameas_l{ly_n}"
    suffix = 2
    while cand in used_ids:
        cand = f"{cid}_sameas_l{ly_n}_{suffix}"
        suffix += 1
    used_ids.add(cand)
    return cand


def _layer_has_timed_after(layer: ET.Element, child_idx: int) -> bool:
    for ch in list(layer)[child_idx + 1:]:
        tag = ch.tag.rsplit("}", 1)[-1]
        if tag in ("note", "chord", "rest", "space", "mRest", "mSpace", "beam", "tuplet"):
            return True
        if any(el.tag.rsplit("}", 1)[-1] in ("note", "chord", "rest") for el in ch.iter()):
            return True
    return False


def sync_staff_midbar_clefs(staff_el: ET.Element, used_ids: set[str]) -> int:
    """Mirror mid-bar and trailing primary <clef> elements across sibling layers via @sameas.

    Verovio scopes an inline <clef> inside one layer to that layer only unless sibling
    layers carry <clef sameas="#primary_id"/>. Trailing end-of-bar clefs are mirrored
    unconditionally so the next measure/system inherits the exit staff state.
    """
    layers = staff_el.findall(f"{MEI}layer")
    if len(layers) <= 1:
        return 0

    for ly in layers:
        for ch in list(ly):
            if ch.tag == f"{MEI}clef" and ch.get("sameas") and not ch.get("shape"):
                cid = ch.get(XML_ID)
                ly.remove(ch)
                if cid:
                    used_ids.discard(cid)

    def _ensure_clef_id(clef_el: ET.Element, src_ly: ET.Element, layer_idx: int, child_idx: int) -> str:
        existing = clef_el.get(XML_ID)
        if existing:
            used_ids.add(existing)
            return existing
        staff_part = staff_el.get(XML_ID) or f"st{staff_el.get('n') or '1'}"
        ly_part = src_ly.get("n") or str(layer_idx + 1)
        base = f"{staff_part}_l{ly_part}_cl{child_idx + 1}"
        cand = base
        n = 2
        while cand in used_ids:
            cand = f"{base}_{n}"
            n += 1
        used_ids.add(cand)
        clef_el.set(XML_ID, cand)
        return cand

    primary_clefs: list[tuple[Fraction, int, int, ET.Element, ET.Element, str, str]] = []
    for layer_idx, ly in enumerate(layers):
        pos = Fraction(0)
        for child_idx, ch in enumerate(ly):
            if ch.tag == f"{MEI}clef" and ch.get("shape") and ch.get("line"):
                primary_clefs.append((pos, layer_idx, child_idx, ch, ly, str(ch.get("shape")), str(ch.get("line"))))
            else:
                pos += _xml_event_quarters(ch)

    if not primary_clefs:
        return 0

    primary_clefs.sort(key=lambda item: (item[0], item[1], item[2]))
    inserted = 0
    for onset, layer_idx, child_idx, clef_el, src_ly, _shape, _line in primary_clefs:
        for other_ly in layers:
            if other_ly is src_ly:
                continue
            children = list(other_ly)
            if children and all(ch.tag in (f"{MEI}mRest", f"{MEI}mSpace") for ch in children):
                continue
            pos = Fraction(0)
            target_idx: int | None = None
            for idx, ch in enumerate(children):
                if pos >= onset:
                    target_idx = idx
                    break
                pos += _xml_event_quarters(ch)
            if target_idx is None:
                continue
            tail = children[target_idx:]
            if not any(
                el.tag in (f"{MEI}note", f"{MEI}chord")
                for sub in tail
                for el in sub.iter()
            ):
                continue
            if tail[0].tag == f"{MEI}clef":
                continue
            cid = _ensure_clef_id(clef_el, src_ly, layer_idx, child_idx)
            ly_n = other_ly.get("n") or "x"
            cand = _alloc_sameas_id(cid, ly_n, used_ids)
            other_ly.insert(target_idx, ET.Element(f"{MEI}clef", {XML_ID: cand, "sameas": f"#{cid}"}))
            inserted += 1

    _onset, final_li, final_child_idx, final_clef_el, final_src_ly, final_shape, final_line = primary_clefs[-1]
    live_idx = list(final_src_ly).index(final_clef_el) if final_clef_el in list(final_src_ly) else final_child_idx
    trailing = not _layer_has_timed_after(final_src_ly, live_idx)
    by_id = {el.get(XML_ID): el for el in staff_el.iter() if el.get(XML_ID)}
    for other_ly in layers:
        if other_ly is final_src_ly:
            continue
        children = list(other_ly)
        final_cid = final_clef_el.get(XML_ID)
        already = bool(final_cid) and any(
            ch.tag == f"{MEI}clef" and (ch.get("sameas") or "").removeprefix("#") == final_cid
            for ch in children
        )
        last_clef = next((ch for ch in reversed(children) if ch.tag == f"{MEI}clef"), None)
        last_resolved = _clef_shape_line(last_clef, by_id) if last_clef is not None else None
        final_child = children[-1] if children else None
        already_final = (
            final_child is not None
            and final_child.tag == f"{MEI}clef"
            and (
                (bool(final_cid) and (final_child.get("sameas") or "").removeprefix("#") == final_cid)
                or (final_child.get("shape") == final_shape and final_child.get("line") == final_line)
            )
        )
        needs_exit = False
        if trailing:
            needs_exit = not already_final
        elif last_clef is not None and last_resolved != (final_shape, final_line):
            needs_exit = True
        if already and last_clef is not None and (last_clef.get("sameas") or "").removeprefix("#") == final_cid:
            needs_exit = False
        if already_final:
            needs_exit = False
        if not needs_exit:
            continue
        final_cid = _ensure_clef_id(final_clef_el, final_src_ly, final_li, final_child_idx)
        by_id[final_cid] = final_clef_el
        ly_n = other_ly.get("n") or "x"
        cand = _alloc_sameas_id(final_cid, ly_n, used_ids)
        other_ly.append(ET.Element(f"{MEI}clef", {XML_ID: cand, "sameas": f"#{final_cid}"}))
        inserted += 1
    return inserted


def sync_measure_clefs(measure_el: ET.Element, used_ids: set[str] | None = None) -> int:
    """Run ``sync_staff_midbar_clefs`` on every staff in ``measure_el``."""
    used = used_ids if used_ids is not None else {el.get(XML_ID) for el in measure_el.iter() if el.get(XML_ID)}
    inserted = 0
    for staff in measure_el.findall(f"{MEI}staff"):
        inserted += sync_staff_midbar_clefs(staff, used)
    return inserted


def compile_measure_dsl(
    staff_dsl: dict[str, str | list[str]],
    *,
    measure_id: str,
    measure_n: str,
    facs: str | None = None,
    right: str | None = None,
    left: str | None = None,
    existing_ids: set[str] | None = None,
    meter_quarters: Fraction | None = None,
) -> CompileResult:
    """Compile a complete measure from per-staff DSL into a valid MEI 5.1 ``<measure>``."""
    if not isinstance(staff_dsl, dict):
        raise DSLSyntaxError("staff_dsl must be a dict of staff keys to layer DSL")
    seen_keys: set[str] = set()
    for raw_key in staff_dsl:
        key = validate_staff_key(raw_key)
        if key in seen_keys:
            raise DSLSyntaxError(f"Duplicate staff key {key!r}")
        seen_keys.add(key)

    used = set(existing_ids or ())
    used.add(measure_id)
    m_attrs: dict[str, str] = {XML_ID: measure_id, "n": str(measure_n)}
    if facs:
        m_attrs["facs"] = facs
    if left:
        m_attrs["left"] = left
    if right:
        m_attrs["right"] = right
    measure_el = ET.Element(f"{MEI}measure", m_attrs)

    all_controls: list[ET.Element] = []
    all_open_out: list[dict[str, Any]] = []
    all_open_in: list[dict[str, Any]] = []
    layer_durs: dict[tuple[str, str], Fraction | None] = {}

    def _staff_sort(k: str) -> tuple[int, str]:
        return (int(k), "") if k.isdigit() else (999, k)

    for staff_n in sorted(staff_dsl, key=_staff_sort):
        layers = _normalize_layers_spec(staff_dsl[staff_n])
        s_alloc = _IdAllocator(f"{measure_id}_s{staff_n}", used)
        staff_el = ET.SubElement(measure_el, f"{MEI}staff", {XML_ID: s_alloc.next_id("st"), "n": str(staff_n)})
        used.update(s_alloc.used)
        for layer_idx, dsl_str in enumerate(layers, start=1):
            layer_el, controls, open_out, open_in, dur_q = compile_layer_dsl(
                dsl_str,
                measure_id=measure_id,
                staff_n=str(staff_n),
                layer_n=str(layer_idx),
                existing_ids=used,
                meter_quarters=meter_quarters,
            )
            staff_el.append(layer_el)
            all_controls.extend(controls)
            all_open_out.extend(open_out)
            all_open_in.extend(open_in)
            layer_durs[(str(staff_n), str(layer_idx))] = dur_q
        sync_staff_midbar_clefs(staff_el, used)

    for ctrl in all_controls:
        measure_el.append(ctrl)

    if existing_ids is not None:
        existing_ids.update(used)

    return CompileResult(
        measure=measure_el,
        open_ties_out=all_open_out,
        open_ties_in=all_open_in,
        layer_durations=layer_durs,
    )


def _format_note_pitch(note_el: ET.Element, *, include_dur: bool, tie_starts: set[str], tie_ends: set[str]) -> str:
    pname = (note_el.get("pname") or "?").lower()
    oct_s = note_el.get("oct") or "?"
    acc = note_el.get("accid")
    if not acc:
        for ch in note_el:
            if ch.tag.rsplit("}", 1)[-1] == "accid" and ch.get("accid"):
                acc = ch.get("accid")
                break
    acc_sym = MEI_TO_ACCID.get(acc or "", "")
    nid = note_el.get(XML_ID, "")
    prefix = "~" if nid in tie_ends else ""
    suffix_tie = "~" if nid in tie_starts else ""
    if not include_dur:
        return f"{prefix}{pname}{acc_sym}{oct_s}{suffix_tie}"
    dur = note_el.get("dur") or "?"
    dots_n = int(note_el.get("dots")) if (note_el.get("dots") or "").isdigit() else 0
    return f"{prefix}{pname}{acc_sym}{oct_s}:{dur}{'.' * dots_n}{suffix_tie}"


def _timed_events_in(container: ET.Element) -> list[ET.Element]:
    events: list[ET.Element] = []
    for child in container:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag in ("beam", "tuplet"):
            events.extend(_timed_events_in(child))
        elif tag in ("note", "chord", "rest", "space", "mRest", "mSpace"):
            events.append(child)
    return events


def _breaksec_marker(el: ET.Element) -> str | None:
    raw = el.get("breaksec")
    if not raw or not str(raw).isdigit() or int(raw) < 1:
        return None
    return "|" if int(raw) == 1 else f"|{int(raw)}"


def _serialize_container(
    container: ET.Element,
    *,
    tie_starts: set[str],
    tie_ends: set[str],
    fermata_ids: set[str],
    include_ids: bool = False,
    in_beam: bool = False,
    beam_last_timed: ET.Element | None = None,
) -> list[str]:
    out: list[str] = []
    local_last = beam_last_timed
    if in_beam and local_last is None:
        timed = _timed_events_in(container)
        local_last = timed[-1] if timed else None
    for child in container:
        tag = child.tag.rsplit("}", 1)[-1]
        cid = child.get(XML_ID, "")
        fm = "@fermata" if cid in fermata_ids else ""
        id_tag = f"{{{cid}}}" if include_ids and cid else ""
        if tag == "beam":
            timed = _timed_events_in(child)
            inner = _serialize_container(
                child, tie_starts=tie_starts, tie_ends=tie_ends, fermata_ids=fermata_ids,
                include_ids=include_ids, in_beam=True, beam_last_timed=timed[-1] if timed else None,
            )
            out.append("[" + " ".join(inner) + "]")
        elif tag == "tuplet":
            num = child.get("num") or "3"
            numbase = child.get("numbase") or "2"
            inner = _serialize_container(
                child, tie_starts=tie_starts, tie_ends=tie_ends, fermata_ids=fermata_ids,
                include_ids=include_ids, in_beam=in_beam, beam_last_timed=local_last,
            )
            trailing_marker = None
            timed = _timed_events_in(child)
            last_timed = timed[-1] if timed else None
            if in_beam and last_timed is not None and last_timed is not local_last:
                trailing_marker = _breaksec_marker(last_timed)
                if trailing_marker and inner and inner[-1] == trailing_marker:
                    inner = inner[:-1]
            tup_id = f"{{{cid}}}" if include_ids and cid else ""
            out.append(f"tuplet({num}:{numbase}){tup_id}[" + " ".join(inner) + "]")
            if trailing_marker:
                out.append(trailing_marker)
        elif tag == "clef":
            if not child.get("shape") and child.get("sameas"):
                continue
            out.append(f"clef({child.get('shape', '?')}{child.get('line', '?')}){id_tag}")
        elif tag in ("mRest", "mSpace"):
            out.append(f"{tag}{fm}{id_tag}")
        elif tag in ("rest", "space"):
            dur = child.get("dur") or "?"
            dots_n = int(child.get("dots")) if (child.get("dots") or "").isdigit() else 0
            kind = "r" if tag == "rest" else "s"
            cs = f"@s{child.get('staff')}" if child.get("staff") else ""
            out.append(f"{kind}:{dur}{'.' * dots_n}{cs}{fm}{id_tag}")
        elif tag == "note":
            cs = f"@s{child.get('staff')}" if child.get("staff") else ""
            sd = f":{child.get('stem.dir')}" if child.get("stem.dir") in ("up", "down") else ""
            token = _format_note_pitch(child, include_dur=True, tie_starts=tie_starts, tie_ends=tie_ends) + cs + sd + fm + id_tag
            out.append(token)
            marker = _breaksec_marker(child)
            if in_beam and marker and child is not local_last:
                out.append(marker)
        elif tag == "chord":
            dur = child.get("dur") or "?"
            dots_n = int(child.get("dots")) if (child.get("dots") or "").isdigit() else 0
            cs = f"@s{child.get('staff')}" if child.get("staff") else ""
            sd = f":{child.get('stem.dir')}" if child.get("stem.dir") in ("up", "down") else ""
            members = [
                _format_note_pitch(n, include_dur=False, tie_starts=tie_starts, tie_ends=tie_ends)
                + (f"{{{n.get(XML_ID, '')}}}" if include_ids and n.get(XML_ID) else "")
                for n in child.findall(f"{MEI}note")
            ]
            out.append(f"({' '.join(members)}):{dur}{'.' * dots_n}{cs}{sd}{fm}{id_tag}")
            marker = _breaksec_marker(child)
            if in_beam and marker and child is not local_last:
                out.append(marker)
    return out


def mei_measure_to_dsl(
    measure_el: ET.Element,
    *,
    all_ties: Iterable[ET.Element] | None = None,
    include_ids: bool = False,
) -> dict[str, list[str]]:
    """Serialize an MEI ``<measure>`` element into the compact per-staff/layer DSL format."""
    tie_starts: set[str] = set()
    tie_ends: set[str] = set()
    tie_source = all_ties if all_ties is not None else measure_el.findall(f".//{MEI}tie")
    for tie in tie_source:
        sid = (tie.get("startid") or "").removeprefix("#")
        eid = (tie.get("endid") or "").removeprefix("#")
        if sid:
            tie_starts.add(sid)
        if eid:
            tie_ends.add(eid)
    fermata_ids = {
        (f.get("startid") or "").removeprefix("#")
        for f in measure_el.findall(f".//{MEI}fermata")
        if f.get("startid")
    }

    result: dict[str, list[str]] = {}
    for staff in measure_el.findall(f"{MEI}staff"):
        sn = staff.get("n") or "?"
        layers_out: list[str] = []
        for layer in staff.findall(f"{MEI}layer"):
            toks = _serialize_container(
                layer,
                tie_starts=tie_starts,
                tie_ends=tie_ends,
                fermata_ids=fermata_ids,
                include_ids=include_ids,
            )
            layers_out.append(" ".join(toks))
        result[sn] = layers_out
    return result
