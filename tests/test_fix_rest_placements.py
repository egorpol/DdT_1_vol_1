"""Unit tests for scripts/fix_rest_placements.py (vertical @loc and horizontal @ho)."""
from __future__ import annotations

from pathlib import Path
from lxml import etree

from scripts.fix_rest_placements import (
    NS_M,
    _boxes_overlap,
    _render_and_extract,
    optimize_rest_placements,
)

SAMPLE_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead>
    <fileDesc>
      <titleStmt><title>Rest Placement Test</title></titleStmt>
      <pubStmt/>
    </fileDesc>
  </meiHead>
  <music>
    <body>
      <mdiv>
        <score>
          <scoreDef>
            <staffGrp symbol="brace">
              <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="2" meter.sym="cut"/>
              <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="2" meter.sym="cut"/>
            </staffGrp>
          </scoreDef>
          <section>
            <measure xml:id="m1" n="1">
              <staff n="1">
                <layer n="1"><mRest xml:id="m1_s1_l1_r1"/></layer>
                <layer n="2">
                  <note xml:id="m1_n1" dur="1" oct="3" pname="a"/>
                  <note xml:id="m1_n2" dur="2" oct="4" pname="d"/>
                  <note xml:id="m1_n3" dur="2" oct="4" pname="c"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1"><mRest xml:id="m1_s2_l1_r1"/></layer>
                <layer n="2"><mRest xml:id="m1_s2_l2_r1"/></layer>
              </staff>
            </measure>
            <measure xml:id="m2" n="2">
              <staff n="1">
                <layer n="1">
                  <note xml:id="m2_n1" dur="1" oct="4" pname="e"/>
                  <rest xml:id="m2_s1_l1_r1" dur="1"/>
                </layer>
                <layer n="2">
                  <note xml:id="m2_n2" dur="2" oct="4" pname="c"/>
                  <note xml:id="m2_n3" dur="2" oct="3" pname="b"/>
                  <note xml:id="m2_n4" dur="4" oct="3" pname="a"/>
                  <note xml:id="m2_n5" dur="4" oct="3" pname="b"/>
                  <note xml:id="m2_n6" dur="4" oct="4" pname="c"/>
                  <note xml:id="m2_n7" dur="4" oct="4" pname="d"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <note xml:id="m2_b1" dur="1" oct="3" pname="a"/>
                  <note xml:id="m2_b2" dur="2" oct="3" pname="g"/>
                  <note xml:id="m2_b3" dur="2" oct="3" pname="f"/>
                </layer>
                <layer n="2">
                  <note xml:id="m2_b4" dur="1" oct="3" pname="d"/>
                  <rest xml:id="m2_s2_l2_r1" dur="1" ploc="g" oloc="2"/>
                </layer>
              </staff>
            </measure>
            <scoreDef meter.count="4" meter.unit="4" meter.sym="common"/>
            <measure xml:id="m3" n="3">
              <staff n="1">
                <layer n="1">
                  <note xml:id="m3_n1" dur="2" oct="4" pname="f"/>
                  <rest xml:id="m3_s1_l1_r1" dur="2"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <note xml:id="m3_b1" dur="4" oct="3" pname="d"/>
                  <note xml:id="m3_b2" dur="4" oct="3" pname="e"/>
                  <note xml:id="m3_b3" dur="4" oct="3" pname="f"/>
                  <note xml:id="m3_b4" dur="4" oct="3" pname="g"/>
                </layer>
              </staff>
            </measure>
          </section>
        </score>
      </mdiv>
    </body>
  </music>
</mei>
"""


def test_stacked_mrest_and_half_bar_centering_and_idempotency(tmp_path: Path) -> None:
    mei_path = tmp_path / "sample.mei"
    mei_path.write_text(SAMPLE_MEI, encoding="utf-8")

    out1, rep1 = optimize_rest_placements(mei_path)
    root = etree.fromstring(out1)

    # Stacked 2-voice mRest in m.1 staff 2 sits cleanly inside space 4 (loc=8) and space 1 (loc=2)
    mr1 = root.xpath(".//m:mRest[@xml:id='m1_s2_l1_r1']", namespaces=NS_M)[0]
    mr2 = root.xpath(".//m:mRest[@xml:id='m1_s2_l2_r1']", namespaces=NS_M)[0]
    assert mr1.get("loc") == "8"
    assert mr2.get("loc") == "2"

    # Half-bar dur=1 rests in 4/2 and half-bar dur=2 rest in 4/4 receive positive @ho centering
    r_m2_top = root.xpath(".//m:rest[@xml:id='m2_s1_l1_r1']", namespaces=NS_M)[0]
    r_m2_bot = root.xpath(".//m:rest[@xml:id='m2_s2_l2_r1']", namespaces=NS_M)[0]
    r_m3_top = root.xpath(".//m:rest[@xml:id='m3_s1_l1_r1']", namespaces=NS_M)[0]
    assert float(r_m2_top.get("ho") or "0") >= 0.8
    assert float(r_m2_bot.get("ho") or "0") >= 0.8
    assert float(r_m3_top.get("ho") or "0") >= 0.8

    # Hand-authored @ploc/@oloc on m2_s2_l2_r1 is preserved without overwriting with @loc
    assert r_m2_bot.get("ploc") == "g"
    assert r_m2_bot.get("oloc") == "2"
    assert r_m2_bot.get("loc") is None

    # Zero exact SVG collisions on all placed rests
    rendered = _render_and_extract(out1)
    for mr in rendered.values():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                assert not _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0)

    # Strict idempotency
    mei_path2 = tmp_path / "sample2.mei"
    mei_path2.write_bytes(out1)
    out2, rep2 = optimize_rest_placements(mei_path2)
    assert out2 == out1
    assert rep2["ho_edits"] == rep1["ho_edits"]


POLYPHONIC_SHORT_RESTS_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead>
    <fileDesc>
      <titleStmt><title>Polyphonic Short Rests Test</title></titleStmt>
      <pubStmt/>
    </fileDesc>
  </meiHead>
  <music>
    <body>
      <mdiv>
        <score>
          <scoreDef>
            <staffGrp symbol="brace">
              <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="2" meter.sym="cut"/>
              <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="2" meter.sym="cut"/>
            </staffGrp>
          </scoreDef>
          <section>
            <measure xml:id="m22" n="22">
              <staff n="1">
                <layer n="1">
                  <note xml:id="m22_s1_n1" dur="1" oct="5" pname="c"/>
                  <note xml:id="m22_s1_n2" dur="1" oct="5" pname="d"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <note xml:id="m22_t1" dur="2" oct="3" pname="f"/>
                  <note xml:id="m22_t2" dur="2" oct="3" pname="g"/>
                  <rest xml:id="m22_t_r1" dur="4"/>
                  <note xml:id="m22_t3" dur="4" oct="4" pname="d"/>
                  <note xml:id="m22_t4" dur="2" oct="4" pname="c"/>
                </layer>
                <layer n="2">
                  <note xml:id="m22_b1" dur="2" oct="3" pname="d"/>
                  <note xml:id="m22_b2" dur="4" oct="3" pname="e"/>
                  <note xml:id="m22_b3" dur="4" oct="3" pname="c" dots="1"/>
                  <note xml:id="m22_b4" dur="8" oct="3" pname="c"/>
                  <note xml:id="m22_b5" dur="4" oct="2" pname="b"/>
                  <note xml:id="m22_b6" dur="2" oct="3" pname="c"/>
                </layer>
              </staff>
            </measure>
            <measure xml:id="m25" n="25">
              <staff n="1">
                <layer n="1">
                  <note xml:id="m25_s1" dur="2" oct="4" pname="g"/>
                  <rest xml:id="m25_s_r1" dur="4"/>
                  <note xml:id="m25_s2" dur="4" oct="5" pname="d" dots="1"/>
                  <note xml:id="m25_s3" dur="8" oct="5" pname="d"/>
                  <note xml:id="m25_s4" dur="4" oct="5" pname="c"/>
                  <note xml:id="m25_s5" dur="2" oct="4" pname="b"/>
                </layer>
                <layer n="2">
                  <note xml:id="m25_a1" dur="4" oct="4" pname="d"/>
                  <note xml:id="m25_a2" dur="4" oct="4" pname="g" dots="1"/>
                  <note xml:id="m25_a3" dur="8" oct="4" pname="g"/>
                  <note xml:id="m25_a4" dur="4" oct="4" pname="f"/>
                  <rest xml:id="m25_a_r1" dur="4"/>
                  <note xml:id="m25_a5" dur="4" oct="4" pname="a" dots="1"/>
                  <note xml:id="m25_a6" dur="8" oct="4" pname="a"/>
                  <note xml:id="m25_a7" dur="4" oct="4" pname="g"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <note xml:id="m25_b1" dur="1" oct="3" pname="g"/>
                  <note xml:id="m25_b2" dur="1" oct="3" pname="d"/>
                </layer>
              </staff>
            </measure>
            <measure xml:id="m34" n="34">
              <staff n="1">
                <layer n="1">
                  <note xml:id="m34_s1" dur="2" oct="4" pname="g"/>
                  <rest xml:id="m34_s_r1" dur="8"/>
                  <beam>
                    <note xml:id="m34_s2" dur="8" oct="4" pname="g"/>
                    <note xml:id="m34_s3" dur="8" oct="4" pname="b"/>
                    <note xml:id="m34_s4" dur="8" oct="5" pname="c"/>
                  </beam>
                  <note xml:id="m34_s5" dur="2" oct="5" pname="d" dots="1"/>
                  <note xml:id="m34_s6" dur="4" oct="4" pname="b"/>
                </layer>
                <layer n="2">
                  <note xml:id="m34_a1" dur="1" oct="4" pname="d"/>
                  <note xml:id="m34_a2" dur="4" oct="3" pname="a"/>
                  <note xml:id="m34_a3" dur="4" oct="4" pname="d"/>
                  <rest xml:id="m34_a_r1" dur="4"/>
                  <note xml:id="m34_a4" dur="4" oct="4" pname="g"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <note xml:id="m34_b1" dur="1" oct="3" pname="g"/>
                  <note xml:id="m34_b2" dur="1" oct="3" pname="g"/>
                </layer>
              </staff>
            </measure>
          </section>
        </score>
      </mdiv>
    </body>
  </music>
</mei>
"""


def test_polyphonic_short_rests_separate_voices_and_clear_held_notes(tmp_path: Path) -> None:
    mei_path = tmp_path / "poly_short.mei"
    mei_path.write_text(POLYPHONIC_SHORT_RESTS_MEI, encoding="utf-8")

    out1, _ = optimize_rest_placements(mei_path)
    root = etree.fromstring(out1)
    rendered = _render_and_extract(out1)

    def eff_loc(mid: str, rid: str) -> float:
        mr = rendered[mid]
        rinfo = mr.rests[rid]
        return round(mr.staves[rinfo.staff_n].loc_for_y(rinfo.ty), 1)

    # m.22: Tenor quarter rest clears sustained Bass C3 (loc=3) instead of collapsing to loc=4
    assert eff_loc("m22", "m22_t_r1") >= 7.0

    # m.25: Soprano and Alto quarter rests sit in distinct vertical zones (upper >=6 vs lower <=2)
    sop_loc = eff_loc("m25", "m25_s_r1")
    alt_loc = eff_loc("m25", "m25_a_r1")
    assert sop_loc >= 6.0
    assert alt_loc <= 2.0
    assert sop_loc - alt_loc >= 4.0

    # m.34: Soprano eighth rest stays high (>=6) and Alto quarter rest stays low (<=2) below held D5
    assert eff_loc("m34", "m34_s_r1") >= 6.0
    assert eff_loc("m34", "m34_a_r1") <= 2.0

    # Zero exact SVG collisions and strict idempotency
    for mr in rendered.values():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                assert not _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0)

    mei_path2 = tmp_path / "poly_short2.mei"
    mei_path2.write_bytes(out1)
    out2, _ = optimize_rest_placements(mei_path2)
    assert out2 == out1
