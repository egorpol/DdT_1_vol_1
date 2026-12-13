"""Verify Max Seiffert's 46 Kritische Bemerkungen transcription and lookup helpers."""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import load_kritische_bemerkungen, lookup_kritische_bemerkungen

KB_PATH = ROOT / "validation" / "kritische_bemerkungen.json"


def test_kritische_bemerkungen_counts_and_integrity():
    data = json.loads(KB_PATH.read_text(encoding="utf-8"))
    entries = data["entries"]
    assert len(entries) == 46
    assert data["counts"] == {"part_1": 23, "part_2": 10, "part_3": 13, "total": 46}

    by_part = Counter(e["part"] for e in entries)
    assert by_part == {1: 23, 2: 10, 3: 13}

    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids)) == 46
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys)) == 46

    for e in entries:
        assert isinstance(e["printed_page"], int) and e["printed_page"] >= 5
        assert e["bsb_image"] == f"bsb00023110_{e['printed_page'] + 20:05d}"
        assert e["source_image"] in {"bsb00023110_00016", "bsb00023110_00017"}
        assert isinstance(e["text"], str) and len(e["text"]) > 15


def test_pilot_a_kritische_bemerkungen_lookup():
    entries = load_kritische_bemerkungen(KB_PATH)

    # Pilot A covers printed pp. 5–10 (BSB 00025–00030): exactly 2 entries!
    pilot_hits = [e for e in entries if 5 <= e["printed_page"] <= 10]
    assert [e["key"] for e in pilot_hits] == ["1:6:1:4", "1:10:3:3"]

    hit1 = lookup_kritische_bemerkungen(entries, printed_page=6, system=1, system_measure=4)
    assert len(hit1) == 1
    assert "Tenors e" in hit1[0]["text"]

    hit2 = lookup_kritische_bemerkungen(entries, printed_page=10, system=3, system_measure=3)
    assert len(hit2) == 1
    assert "♯" in hit2[0]["text"] and "8. Note der Oberstimme" in hit2[0]["text"]

    # Page 5 (00025) has zero Kritische Bemerkungen.
    assert lookup_kritische_bemerkungen(entries, printed_page=5) == []

    # Edge cases: system-only (p. 94 Z. 7) and page-only (p. 196 heading) entries match cleanly.
    p94 = lookup_kritische_bemerkungen(entries, printed_page=94, system=7)
    assert len(p94) == 1 and p94[0]["id"] == "kb_24"
    p196 = lookup_kritische_bemerkungen(entries, printed_page=196, system=1)
    assert len(p196) == 1 and p196[0]["id"] == "kb_43"
