"""Per-zone-system context bundle builder for Stage 2 multimodal vision agents.

Assembles all musical, structural, diagnostic, and critical-apparatus context
needed to edit one printed system accurately without peeking across the whole
document:
  - Running incoming state: active clefs per staff, key signature, meter signature,
    active cross-bar ties entering bar 1 of the system, active Versus heading.
  - Current measure digests: compact DSL per staff/layer (plain AND with @xml:id tags),
    event inventory, barlines, mid-bar clefs, duration fills.
  - Current CAMAT consistency & musical_lint findings filtered to the system.
  - Matching Max Seiffert Kritische Bemerkungen for (printed_page, system).
  - Local image paths: BSB facsimile system & measure crops, current Verovio system crop.
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any

from edition_pipeline.edition_config import edition_root_for, load_edition_config

from .dsl import MEI, VALID_DURS, XML_ID, mei_measure_to_dsl

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KB_PATH = load_edition_config(ROOT).kb_path(ROOT)


def load_kritische_bemerkungen(kb_path: Path = DEFAULT_KB_PATH) -> list[dict[str, Any]]:
    if not Path(kb_path).is_file():
        return []
    data = json.loads(Path(kb_path).read_text(encoding="utf-8"))
    return list(data.get("entries", []))


def lookup_kritische_bemerkungen(
    entries: list[dict[str, Any]],
    *,
    printed_page: int,
    system: int | None = None,
    system_measure: int | None = None,
) -> list[dict[str, Any]]:
    """Return matching Kritische Bemerkungen for a printed page / system / system-local measure."""
    hits: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("printed_page") != printed_page:
            continue
        if system is not None and entry.get("system") is not None and entry.get("system") != system:
            continue
        if system_measure is not None:
            covered = entry.get("measures") or ([entry["measure"]] if entry.get("measure") is not None else [])
            if covered and system_measure not in covered:
                continue
        hits.append(entry)
    return hits


def _element_dur_quarters(el: ET.Element, meter_quarters: Fraction) -> Fraction:
    tag = el.tag.rsplit("}", 1)[-1]
    if tag in ("mRest", "mSpace"):
        return meter_quarters
    if tag == "beam":
        return sum((_element_dur_quarters(ch, meter_quarters) for ch in el), Fraction(0))
    if tag == "tuplet":
        try:
            num, numbase = int(el.get("num") or "1"), int(el.get("numbase") or "1")
            ratio = Fraction(numbase, num) if num > 0 and numbase > 0 else Fraction(1)
        except ValueError:
            ratio = Fraction(1)
        return sum((_element_dur_quarters(ch, meter_quarters) for ch in el), Fraction(0)) * ratio
    if tag in ("note", "chord", "rest", "space"):
        if el.get("grace") is not None:
            return Fraction(0)
        base = VALID_DURS.get(el.get("dur", ""), Fraction(0))
        dots = int(el.get("dots")) if (el.get("dots") or "").isdigit() else 0
        return base * (2 - Fraction(1, 2**dots))
    return Fraction(0)


def _extract_top_state(root: ET.Element) -> dict[str, Any]:
    top_sd = root.find(f".//{MEI}score/{MEI}scoreDef")
    clefs: dict[str, str] = {}
    key_sig = "0"
    meter = {"count": "4", "unit": "4", "sym": None}

    if top_sd is not None:
        ks = top_sd.find(f"{MEI}keySig")
        if ks is not None and ks.get("sig") is not None:
            key_sig = ks.get("sig", "0")
        elif top_sd.get("keysig"):
            key_sig = top_sd.get("keysig", "0")

        ms = top_sd.find(f"{MEI}meterSig")
        if ms is not None:
            meter = {
                "count": ms.get("count", "4"),
                "unit": ms.get("unit", "4"),
                "sym": ms.get("sym"),
            }

        for sdef in top_sd.findall(f".//{MEI}staffDef"):
            sn = sdef.get("n")
            if not sn:
                continue
            cl = sdef.find(f"{MEI}clef")
            if cl is not None and cl.get("shape") and cl.get("line"):
                clefs[sn] = f"{cl.get('shape')}{cl.get('line')}"
            elif sdef.get("clef.shape") and sdef.get("clef.line"):
                clefs[sn] = f"{sdef.get('clef.shape')}{sdef.get('clef.line')}"
            sks = sdef.find(f"{MEI}keySig")
            if sks is not None and sks.get("sig") is not None:
                key_sig = sks.get("sig", key_sig)
            sms = sdef.find(f"{MEI}meterSig")
            if sms is not None and sms.get("count") and sms.get("unit"):
                meter = {
                    "count": sms.get("count", meter["count"]),
                    "unit": sms.get("unit", meter["unit"]),
                    "sym": sms.get("sym"),
                }

    if not clefs:
        clefs = {"1": "G2", "2": "F4"}
    return {"clefs": clefs, "key_sig": key_sig, "meter": meter}


def build_page_system_bundles(
    mei_path: Path,
    *,
    printed_page: int,
    bsb_stem: str,
    zone_systems: list[list[dict[str, Any]]],
    facs_crops: dict[str, Any] | None = None,
    verovio_crops: dict[str, Any] | None = None,
    gate_report: dict[str, Any] | None = None,
    kb_entries: list[dict[str, Any]] | None = None,
    initial_state: dict[str, Any] | None = None,
    system_offset: int = 0,
) -> list[dict[str, Any]]:
    """Build structured context bundles for every zone-system on a page."""
    root = ET.parse(mei_path).getroot()
    sec = root.find(f".//{MEI}section")
    if sec is None:
        raise ValueError(f"MEI missing <section>: {mei_path}")

    repo_root = edition_root_for(mei_path)
    kb = kb_entries if kb_entries is not None else load_kritische_bemerkungen(load_edition_config(repo_root).kb_path(repo_root))
    all_ties = list(root.findall(f".//{MEI}tie"))

    # Map note_id -> (measure_id, staff_n, layer_n, pname, oct) for cross-bar tie tracking.
    note_meta: dict[str, dict[str, Any]] = {}
    measures_by_id: dict[str, ET.Element] = {}
    measure_order: list[str] = []
    for m in sec.findall(f"{MEI}measure"):
        mid = m.get(XML_ID, "")
        measures_by_id[mid] = m
        measure_order.append(mid)
        for st in m.findall(f"{MEI}staff"):
            sn = st.get("n", "")
            for ly in st.findall(f"{MEI}layer"):
                ln = ly.get("n", "")
                for n in ly.iter(f"{MEI}note"):
                    nid = n.get(XML_ID, "")
                    if nid:
                        note_meta[nid] = {
                            "measure_id": mid,
                            "measure_n": m.get("n", ""),
                            "staff": sn,
                            "layer": ln,
                            "pname": n.get("pname", ""),
                            "oct": n.get("oct", ""),
                        }

    # Pre-index cross-bar ties entering each measure.
    ties_entering: dict[str, list[dict[str, Any]]] = {}
    for tie in all_ties:
        sid = (tie.get("startid") or "").removeprefix("#")
        eid = (tie.get("endid") or "").removeprefix("#")
        sm = note_meta.get(sid)
        em = note_meta.get(eid)
        if sm and em and sm["measure_id"] != em["measure_id"]:
            ties_entering.setdefault(em["measure_id"], []).append({
                "tie_id": tie.get(XML_ID, ""),
                "from_measure_id": sm["measure_id"],
                "from_measure_n": sm["measure_n"],
                "startid": sid,
                "endid": eid,
                "staff": em["staff"],
                "layer": em["layer"],
                "pitch": f"{em['pname']}{em['oct']}",
            })

    # Walk section in document order to track running state (clefs, key, meter) at every measure.
    state = _extract_top_state(root)
    if initial_state:
        if "clefs" in initial_state:
            state["clefs"].update(initial_state["clefs"])
        if "key_sig" in initial_state:
            state["key_sig"] = initial_state["key_sig"]
        if "meter" in initial_state:
            state["meter"] = dict(initial_state["meter"])

    state_before_measure: dict[str, dict[str, Any]] = {}
    for child in sec:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "scoreDef":
            ks = child.find(f".//{MEI}keySig")
            if ks is not None and ks.get("sig") is not None:
                state["key_sig"] = ks.get("sig", state["key_sig"])
            ms = child.find(f".//{MEI}meterSig")
            if ms is not None and ms.get("count") and ms.get("unit"):
                state["meter"] = {
                    "count": ms.get("count"),
                    "unit": ms.get("unit"),
                    "sym": ms.get("sym"),
                }
            for sdef in child.findall(f".//{MEI}staffDef"):
                sn = sdef.get("n")
                if not sn:
                    continue
                cl = sdef.find(f"{MEI}clef")
                if cl is not None and cl.get("shape") and cl.get("line"):
                    state["clefs"][sn] = f"{cl.get('shape')}{cl.get('line')}"
                elif sdef.get("clef.shape") and sdef.get("clef.line"):
                    state["clefs"][sn] = f"{sdef.get('clef.shape')}{sdef.get('clef.line')}"
        elif tag == "measure":
            mid = child.get(XML_ID, "")
            state_before_measure[mid] = {
                "clefs": dict(state["clefs"]),
                "key_sig": state["key_sig"],
                "meter": dict(state["meter"]),
            }
            for st in child.findall(f"{MEI}staff"):
                sn = st.get("n")
                if not sn:
                    continue
                for cl in st.findall(f".//{MEI}clef"):
                    if cl.get("shape") and cl.get("line"):
                        state["clefs"][sn] = f"{cl.get('shape')}{cl.get('line')}"

    per_measure_findings = (gate_report or {}).get("per_measure_findings", {})
    facs_sys_by_num = {s["system"]: s for s in (facs_crops or {}).get("systems", [])}
    unruled_meas_pngs = (facs_crops or {}).get("unruled_measure_pngs")
    ruler_meas_pngs = (facs_crops or {}).get("ruler_measure_pngs") or {}
    facs_meas_pngs = (facs_crops or {}).get("measure_pngs", {})
    verovio_sys_by_num = {s["system"]: s for s in (verovio_crops or {}).get("systems", [])}
    verovio_meas_pngs = (verovio_crops or {}).get("measure_pngs", {})

    bundles: list[dict[str, Any]] = []
    for sys_idx, zones in enumerate(zone_systems, start=1):
        sys_mids = [z.get("measure_id", "") for z in zones if z.get("measure_id")]
        first_mid = sys_mids[0] if sys_mids else ""
        incoming = state_before_measure.get(first_mid, state)
        incoming_ties = ties_entering.get(first_mid, [])

        measures_digest: list[dict[str, Any]] = []
        sys_findings: list[dict[str, Any]] = []

        for sys_bar_idx, z in enumerate(zones, start=1):
            mid = z.get("measure_id", "")
            m_el = measures_by_id.get(mid) if mid else None
            m_state = state_before_measure.get(mid, incoming)
            try:
                mc = int(m_state["meter"].get("count") or 4)
                mu = int(m_state["meter"].get("unit") or 4)
            except (TypeError, ValueError):
                mc, mu = 4, 4
            expected_q = Fraction(mc * 4, mu) if mu > 0 else Fraction(4)

            dsl_plain: dict[str, list[str]] = {}
            dsl_with_ids: dict[str, list[str]] = {}
            layer_fills: dict[str, dict[str, Any]] = {}
            stray_artics: list[dict[str, str]] = []
            if m_el is not None:
                dsl_plain = mei_measure_to_dsl(m_el, all_ties=all_ties, include_ids=False)
                dsl_with_ids = mei_measure_to_dsl(m_el, all_ties=all_ties, include_ids=True)
                m_parents = {ch: par for par in m_el.iter() for ch in par}
                for art in m_el.iter(f"{MEI}artic"):
                    par = m_parents.get(art)
                    stray_artics.append({
                        "xml_id": art.get(XML_ID, ""),
                        "artic": art.get("artic", ""),
                        "parent_id": par.get(XML_ID, "") if par is not None else "",
                    })
                for st in m_el.findall(f"{MEI}staff"):
                    sn = st.get("n", "?")
                    for ly in st.findall(f"{MEI}layer"):
                        ln = ly.get("n", "?")
                        actual_q = sum((_element_dur_quarters(ch, expected_q) for ch in ly), Fraction(0))
                        layer_fills[f"{sn}.{ln}"] = {
                            "actual_quarters": str(actual_q),
                            "expected_quarters": str(expected_q),
                            "delta_quarters": str(actual_q - expected_q),
                            "complete": actual_q == expected_q,
                        }

            m_n = m_el.get("n", "") if m_el is not None else ""
            m_findings = list(per_measure_findings.get(mid, []))
            if m_n and f"n:{m_n}" in per_measure_findings:
                m_findings.extend(per_measure_findings[f"n:{m_n}"])
            sys_findings.extend(m_findings)

            bar_kb = lookup_kritische_bemerkungen(
                kb,
                printed_page=printed_page,
                system=sys_idx + system_offset,
                system_measure=sys_bar_idx,
            )

            measures_digest.append({
                "system_measure_index": sys_bar_idx,
                "measure_id": mid,
                "measure_n": m_n,
                "is_placeholder": m_el is not None and m_el.get("type") == "omr-placeholder",
                "omr_dropped": z.get("omr_dropped", m_el is None),
                "omr_merged_source": z.get("omr_merged_source", False),
                "omr_merged_continuation": z.get("omr_merged_continuation", False),
                "paired_measure_id": z.get("paired_measure_id"),
                "alignment_op": z.get("alignment_op"),
                "raw_measure_id": z.get("raw_measure_id", mid),
                "raw_measure_n": z.get("raw_measure_n", m_n),
                "zone_id": z["zone_id"],
                "facs": f"#{z['zone_id']}",
                "right_barline": m_el.get("right") if m_el is not None else None,
                "meter": m_state["meter"],
                "clefs_entering": m_state["clefs"],
                "dsl": dsl_plain,
                "dsl_with_ids": dsl_with_ids,
                "layer_fills": layer_fills,
                "stray_artics": stray_artics,
                "findings": m_findings,
                "kritische_bemerkungen": bar_kb,
                "crops": {
                    "facs_measure_png": facs_meas_pngs.get(mid) or facs_meas_pngs.get(z["zone_id"]),
                    "verovio_measure_png": verovio_meas_pngs.get(mid),
                    "facs_measure_has_ruler": mid in ruler_meas_pngs,
                    **({"facs_measure_unruled_png": unruled_meas_pngs.get(mid) or unruled_meas_pngs.get(z["zone_id"])}
                       if unruled_meas_pngs is not None else {}),
                },
            })

        sys_kb = lookup_kritische_bemerkungen(kb, printed_page=printed_page, system=sys_idx + system_offset)
        bundles.append({
            "bsb_stem": bsb_stem,
            "printed_page": printed_page,
            "system": sys_idx,
            "measure_count": len(zones),
            "measure_ids": sys_mids,
            "incoming_state": {
                "clefs": incoming["clefs"],
                "key_sig": incoming["key_sig"],
                "meter": incoming["meter"],
                "active_cross_bar_ties": incoming_ties,
            },
            "crops": {
                "facs_system_png": facs_sys_by_num.get(sys_idx, {}).get("png"),
                "verovio_system_png": verovio_sys_by_num.get(sys_idx, {}).get("png"),
            },
            "kritische_bemerkungen": sys_kb,
            "findings_count": len(sys_findings),
            "measures": measures_digest,
        })

    return bundles
