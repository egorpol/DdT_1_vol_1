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
                  <rest xml:id="m3_s1_l1_r1" dur="2" ho="12.5"/>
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

    # Half-bar dur=1 rests in 4/2 receive positive @ho centering;
    # in 4/4, half rests stay beat-aligned and any legacy @ho is cleared.
    r_m2_top = root.xpath(".//m:rest[@xml:id='m2_s1_l1_r1']", namespaces=NS_M)[0]
    r_m2_bot = root.xpath(".//m:rest[@xml:id='m2_s2_l2_r1']", namespaces=NS_M)[0]
    r_m3_top = root.xpath(".//m:rest[@xml:id='m3_s1_l1_r1']", namespaces=NS_M)[0]
    assert float(r_m2_top.get("ho") or "0") >= 0.8
    assert float(r_m2_bot.get("ho") or "0") >= 0.8
    assert r_m3_top.get("ho") is None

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


CROSS_STAFF_AND_REGISTER_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead>
    <fileDesc>
      <titleStmt><title>Cross-Staff, Voice-Height &amp; Accidental Test</title></titleStmt>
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
            <!-- m1: Cross-staff Alto on Staff 2 above stacked Staff 2 mRests -->
            <measure xml:id="cx1" n="1">
              <staff n="1">
                <layer n="1">
                  <note xml:id="cx1_s1_l1_n1" dur="1" oct="5" pname="c"/>
                  <note xml:id="cx1_s1_l1_n2" dur="1" oct="4" pname="b"/>
                </layer>
                <layer n="2">
                  <beam>
                    <note xml:id="cx1_s1_l2_n1" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n2" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n3" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n4" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                  </beam>
                  <beam>
                    <note xml:id="cx1_s1_l2_n5" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n6" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n7" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n8" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                  </beam>
                  <beam>
                    <note xml:id="cx1_s1_l2_n9" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n10" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n11" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx1_s1_l2_n12" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                  </beam>
                  <note xml:id="cx1_s1_l2_n13" dur="2" oct="3" pname="a" staff="2" stem.dir="up"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1"><mRest xml:id="cx1_s2_l1_mr"/></layer>
                <layer n="2"><mRest xml:id="cx1_s2_l2_mr"/></layer>
              </staff>
            </measure>
            <!-- m2: Cross-staff Alto on Staff 2 above simultaneous Staff 2 L1 & L2 whole+quarter rests -->
            <measure xml:id="cx2" n="2">
              <staff n="1">
                <layer n="1">
                  <note xml:id="cx2_s1_l1_n1" dur="1" oct="4" pname="d"/>
                  <note xml:id="cx2_s1_l1_n2" dur="1" oct="4" pname="d"/>
                </layer>
                <layer n="2">
                  <beam>
                    <note xml:id="cx2_s1_l2_n1" dur="8" oct="3" pname="b" staff="2" stem.dir="up"/>
                    <note xml:id="cx2_s1_l2_n2" dur="8" oct="3" pname="g" staff="2" stem.dir="up"/>
                    <note xml:id="cx2_s1_l2_n3" dur="8" oct="3" pname="a" staff="2" stem.dir="up"/>
                    <note xml:id="cx2_s1_l2_n4" dur="8" oct="3" pname="d" staff="2" stem.dir="up"/>
                  </beam>
                  <note xml:id="cx2_s1_l2_n5" dur="2" oct="3" pname="e" staff="2" stem.dir="up"/>
                  <note xml:id="cx2_s1_l2_n6" dur="2" oct="3" pname="d" staff="2" stem.dir="up"/>
                  <rest xml:id="cx2_s1_l2_r1" dur="2"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <rest xml:id="cx2_s2_l1_r1" dur="1"/>
                  <rest xml:id="cx2_s2_l1_r2" dur="4"/>
                  <note xml:id="cx2_s2_l1_n1" dur="4" oct="3" pname="a"/>
                  <note xml:id="cx2_s2_l1_n2" dur="2" oct="3" pname="f"/>
                </layer>
                <layer n="2">
                  <rest xml:id="cx2_s2_l2_r1" dur="1"/>
                  <rest xml:id="cx2_s2_l2_r2" dur="4"/>
                  <note xml:id="cx2_s2_l2_n1" dur="4" oct="3" pname="d"/>
                  <note xml:id="cx2_s2_l2_n2" dur="2" oct="2" pname="a"/>
                </layer>
              </staff>
            </measure>
            <!-- m3: High Tenor above bass staff (C4-E4) keeps half + quarter rests high -->
            <measure xml:id="hi1" n="3">
              <staff n="1">
                <layer n="1">
                  <note xml:id="hi1_s1_n1" dur="1" oct="5" pname="c"/>
                  <note xml:id="hi1_s1_n2" dur="1" oct="5" pname="d"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <rest xml:id="hi1_s2_l1_r1" dur="2"/>
                  <note xml:id="hi1_s2_l1_n1" dur="2" oct="4" pname="c"/>
                  <rest xml:id="hi1_s2_l1_r2" dur="4"/>
                  <note xml:id="hi1_s2_l1_n2" dur="4" oct="4" pname="c"/>
                  <note xml:id="hi1_s2_l1_n3" dur="2" oct="4" pname="e"/>
                </layer>
                <layer n="2"><mRest xml:id="hi1_s2_l2_mr"/></layer>
              </staff>
            </measure>
            <!-- m4: Consecutive low Alto rests align + sideways sharp does not blast L1 rest to loc=12 -->
            <measure xml:id="al1" n="4">
              <staff n="1">
                <layer n="1">
                  <note xml:id="al1_s1_l1_n1" dur="2" oct="4" pname="g"/>
                  <note xml:id="al1_s1_l1_n2" dur="2" oct="4" pname="a"/>
                  <rest xml:id="al1_s1_l1_r1" dur="4"/>
                  <note xml:id="al1_s1_l1_n3" dur="4" oct="5" pname="d"/>
                  <note xml:id="al1_s1_l1_n4" dur="2" oct="5" pname="c"/>
                </layer>
                <layer n="2">
                  <rest xml:id="al1_s1_l2_r1" dur="2"/>
                  <rest xml:id="al1_s1_l2_r2" dur="2"/>
                  <note xml:id="al1_s1_l2_n1" dur="2" oct="4" pname="b">
                    <accid accid="f"/>
                  </note>
                  <note xml:id="al1_s1_l2_n2" dur="2" oct="4" pname="c"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1"><mRest xml:id="al1_s2_l1_mr"/></layer>
              </staff>
            </measure>
            <!-- m5: Triple 6/1 breve rests receive even @loc -->
            <scoreDef meter.count="6" meter.unit="1"/>
            <measure xml:id="tr1" n="5">
              <staff n="1">
                <layer n="1">
                  <note xml:id="tr1_s1_l1_n1" dur="breve" oct="5" pname="c"/>
                  <note xml:id="tr1_s1_l1_n2" dur="breve" oct="5" pname="d"/>
                  <note xml:id="tr1_s1_l1_n3" dur="breve" oct="5" pname="e"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <rest xml:id="tr1_s2_l1_r1" dur="breve"/>
                  <note xml:id="tr1_s2_l1_n1" dur="breve" oct="3" pname="g"/>
                  <note xml:id="tr1_s2_l1_n2" dur="breve" oct="3" pname="a"/>
                </layer>
                <layer n="2">
                  <note xml:id="tr1_s2_l2_n1" dur="breve" oct="3" pname="c"/>
                  <note xml:id="tr1_s2_l2_n2" dur="breve" oct="3" pname="d"/>
                  <note xml:id="tr1_s2_l2_n3" dur="breve" oct="3" pname="c"/>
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


def test_cross_staff_voice_height_consecutive_and_breve_rests(tmp_path: Path) -> None:
    mei_path = tmp_path / "cx_reg.mei"
    mei_path.write_text(CROSS_STAFF_AND_REGISTER_MEI, encoding="utf-8")

    out1, _ = optimize_rest_placements(mei_path)
    root = etree.fromstring(out1)
    rendered = _render_and_extract(out1)

    def eff_loc(mid: str, rid: str) -> float:
        mr = rendered[mid]
        rinfo = mr.rests[rid]
        return round(mr.staves[rinfo.staff_n].loc_for_y(rinfo.ty), 1)

    # cx1: Stacked Staff 2 mRests stay cleanly inside Staff 2 below cross-staff Alto (not loc=14)
    cx1_l1 = int(root.xpath(".//m:mRest[@xml:id='cx1_s2_l1_mr']", namespaces=NS_M)[0].get("loc"))
    cx1_l2 = int(root.xpath(".//m:mRest[@xml:id='cx1_s2_l2_mr']", namespaces=NS_M)[0].get("loc"))
    assert cx1_l1 <= 6
    assert cx1_l2 < cx1_l1

    # cx2: Staff 2 L1 whole & quarter rests stay BELOW cross-staff Alto beam (not catapulted to loc=14)
    cx2_l1_w = int(root.xpath(".//m:rest[@xml:id='cx2_s2_l1_r1']", namespaces=NS_M)[0].get("loc"))
    cx2_l2_w = int(root.xpath(".//m:rest[@xml:id='cx2_s2_l2_r1']", namespaces=NS_M)[0].get("loc"))
    cx2_l1_q = int(root.xpath(".//m:rest[@xml:id='cx2_s2_l1_r2']", namespaces=NS_M)[0].get("loc"))
    cx2_l2_q = int(root.xpath(".//m:rest[@xml:id='cx2_s2_l2_r2']", namespaces=NS_M)[0].get("loc"))
    assert cx2_l1_w <= 4
    assert cx2_l2_w < cx2_l1_w
    assert cx2_l1_q <= 4
    assert cx2_l2_q < cx2_l1_q

    # hi1: High Tenor on C4-E4 keeps half and quarter rests near the top of/above the bass staff
    assert eff_loc("hi1", "hi1_s2_l1_r1") >= 8.0
    assert eff_loc("hi1", "hi1_s2_l1_r2") >= 8.0

    # al1: Consecutive Alto half rests stay aligned on the same staff position;
    # Soprano quarter rest above Bb4 clears notehead without getting blasted by the sideways flat
    assert eff_loc("al1", "al1_s1_l2_r1") == eff_loc("al1", "al1_s1_l2_r2")
    assert eff_loc("al1", "al1_s1_l1_r1") <= 10.0

    # tr1: Breve rest in 6/1 stays cleanly inside staff (loc 0..6, even) and collision-free
    tr1_el = root.xpath(".//m:rest[@xml:id='tr1_s2_l1_r1']", namespaces=NS_M)[0]
    tr1_ri = rendered["tr1"].rests["tr1_s2_l1_r1"]
    tr1_geom = rendered["tr1"].staves["2"]
    assert tr1_geom.loc_for_y(tr1_ri.bbox[1]) <= 8.1
    assert tr1_geom.loc_for_y(tr1_ri.bbox[3]) >= -0.1
    if tr1_el.get("loc") is not None:
        assert int(tr1_el.get("loc")) % 2 == 0

    # Zero exact SVG collisions and strict idempotency
    for mr in rendered.values():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                assert not _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0)

    mei_path2 = tmp_path / "cx_reg2.mei"
    mei_path2.write_bytes(out1)
    out2, _ = optimize_rest_placements(mei_path2)
    assert out2 == out1


EDGE_CASES_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead>
    <fileDesc>
      <titleStmt><title>Edge Cases Test</title></titleStmt>
      <pubStmt/>
    </fileDesc>
  </meiHead>
  <music>
    <body>
      <mdiv>
        <score>
          <scoreDef>
            <staffGrp symbol="brace">
              <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="4" meter.sym="common"/>
              <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="4" meter.sym="common"/>
            </staffGrp>
          </scoreDef>
          <section>
            <!-- e1: StaffDef-only 4/4 clears legacy @ho on plain rest, preserves @ho on @ploc/@oloc rest -->
            <measure xml:id="e1" n="1">
              <staff n="1">
                <layer n="1">
                  <rest xml:id="e1_plain" dur="2" ho="9.5"/>
                  <note xml:id="e1_n1" dur="2" oct="5" pname="c"/>
                </layer>
                <layer n="2">
                  <note xml:id="e1_n2" dur="4" oct="4" pname="e"/>
                  <note xml:id="e1_n3" dur="4" oct="4" pname="f"/>
                  <note xml:id="e1_n4" dur="2" oct="4" pname="g"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <rest xml:id="e1_ploc" dur="2" ploc="a" oloc="3" ho="8.0"/>
                  <note xml:id="e1_b1" dur="2" oct="3" pname="c"/>
                </layer>
              </staff>
            </measure>
            <!-- e2: Cross-staff from_below (Staff 2 -> Staff 1) + non-contiguous layers [1, 3] -->
            <measure xml:id="e2" n="2">
              <staff n="1">
                <layer n="1"><mRest xml:id="e2_s1_l1_mr"/></layer>
                <layer n="3"><mRest xml:id="e2_s1_l3_mr"/></layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <beam>
                    <note xml:id="e2_x1" dur="8" oct="4" pname="f" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x2" dur="8" oct="4" pname="g" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x3" dur="16" oct="4" pname="f" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x4" dur="16" oct="4" pname="g" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x5" dur="16" oct="4" pname="f" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x6" dur="16" oct="4" pname="g" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x7" dur="8" oct="4" pname="f" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x8" dur="8" oct="4" pname="g" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x9" dur="8" oct="4" pname="f" staff="1" stem.dir="down"/>
                    <note xml:id="e2_x10" dur="8" oct="4" pname="g" staff="1" stem.dir="down"/>
                  </beam>
                </layer>
              </staff>
            </measure>
            <!-- e3: Single-layer Staff 2 invaded by cross-staff <rest staff="2"/> -->
            <measure xml:id="e3" n="3">
              <staff n="1">
                <layer n="1">
                  <note xml:id="e3_s1_n1" dur="1" oct="5" pname="c"/>
                </layer>
                <layer n="2">
                  <rest xml:id="e3_xrest" dur="4" staff="2" ploc="d" oloc="3"/>
                  <note xml:id="e3_s1_n2" dur="4" oct="4" pname="e"/>
                  <note xml:id="e3_s1_n3" dur="2" oct="4" pname="d"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1">
                  <rest xml:id="e3_s2_r1" dur="4"/>
                  <note xml:id="e3_s2_n1" dur="4" oct="3" pname="c"/>
                  <note xml:id="e3_s2_n2" dur="2" oct="2" pname="g"/>
                </layer>
              </staff>
            </measure>
            <!-- e4: 4/2 tuplet-scaled <rest dur="1"/> must NOT receive half-bar @ho -->
            <scoreDef meter.count="4" meter.unit="2" meter.sym="cut"/>
            <measure xml:id="e4" n="4">
              <staff n="1">
                <layer n="1">
                  <tuplet num="3" numbase="2">
                    <rest xml:id="e4_tup_r1" dur="1"/>
                    <note xml:id="e4_tup_n1" dur="1" oct="5" pname="c"/>
                    <note xml:id="e4_tup_n2" dur="1" oct="5" pname="d"/>
                  </tuplet>
                </layer>
                <layer n="2">
                  <note xml:id="e4_a1" dur="2" oct="4" pname="e"/>
                  <note xml:id="e4_a2" dur="2" oct="4" pname="f"/>
                  <note xml:id="e4_a3" dur="2" oct="4" pname="g"/>
                  <note xml:id="e4_a4" dur="2" oct="4" pname="a"/>
                </layer>
              </staff>
              <staff n="2">
                <layer n="1"><mRest xml:id="e4_s2_mr"/></layer>
              </staff>
            </measure>
          </section>
        </score>
      </mdiv>
    </body>
  </music>
</mei>
"""


def test_edge_cases_staffdef_meter_from_below_layers13_xstaff_rest_and_tuplet(tmp_path: Path) -> None:
    mei_path = tmp_path / "edge.mei"
    mei_path.write_text(EDGE_CASES_MEI, encoding="utf-8")

    out1, _ = optimize_rest_placements(mei_path)
    root = etree.fromstring(out1)
    rendered = _render_and_extract(out1)

    # e1: staffDef-only 4/4 clears plain legacy @ho, preserves @ploc/@oloc @ho
    assert root.xpath(".//m:rest[@xml:id='e1_plain']", namespaces=NS_M)[0].get("ho") is None
    assert root.xpath(".//m:rest[@xml:id='e1_ploc']", namespaces=NS_M)[0].get("ho") == "8.0"

    # e2: non-contiguous layers [1, 3] both placed cleanly ABOVE cross-staff from_below notes
    e2_l1 = int(root.xpath(".//m:mRest[@xml:id='e2_s1_l1_mr']", namespaces=NS_M)[0].get("loc"))
    e2_l3 = int(root.xpath(".//m:mRest[@xml:id='e2_s1_l3_mr']", namespaces=NS_M)[0].get("loc"))
    assert e2_l3 >= 4
    assert e2_l1 > e2_l3

    # e3: single-layer Staff 2 rest clears incoming cross-staff <rest staff="2"/>
    assert root.xpath(".//m:rest[@xml:id='e3_s2_r1']", namespaces=NS_M)[0].get("loc") is not None

    # e4: tuplet-scaled <rest dur="1"/> in 4/2 does not receive half-bar @ho
    assert root.xpath(".//m:rest[@xml:id='e4_tup_r1']", namespaces=NS_M)[0].get("ho") is None

    # Zero exact SVG collisions and strict idempotency
    for mr in rendered.values():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                assert not _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0)

    mei_path2 = tmp_path / "edge2.mei"
    mei_path2.write_bytes(out1)
    out2, _ = optimize_rest_placements(mei_path2)
    assert out2 == out1
