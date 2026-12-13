"""musical_lint: shared accid.ges rule, keyboard/organ checks, and general music lint."""
from __future__ import annotations

import csv
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NS = 'http://www.music-encoding.org/ns/mei'

C_MAJOR = (
    '<scoreDef><staffGrp>'
    '<staffDef n="1" lines="5"><keySig sig="0"/></staffDef>'
    '</staffGrp></scoreDef>'
)
F_MAJOR = (
    '<scoreDef><staffGrp>'
    '<staffDef n="1" lines="5"><keySig sig="1f"/></staffDef>'
    '</staffGrp></scoreDef>'
)


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def wrap(score_def, body):
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<mei xmlns="{NS}">\n<music><body><mdiv><score>\n'
        f'{score_def}\n{body}\n'
        f'</score></mdiv></body></music></mei>\n'
    )


@pytest.fixture
def lint():
    return load('ddt_musical_lint', 'scripts/musical_lint.py')


@pytest.fixture
def regen():
    return load('ddt_regenerate_accid_ges_for_lint', 'scripts/regenerate_accid_ges.py')


def prepare(tmp_path, score_def, body, staff_roles=None):
    mei = tmp_path / 'fixture_corr.mei'
    mei.write_text(wrap(score_def, body), encoding='utf-8')
    (tmp_path / 'validation').mkdir(exist_ok=True)
    work = {'key': 'fixture', 'file': 'fixture_corr.mei'}
    if staff_roles:
        work['staff_roles'] = staff_roles
    (tmp_path / 'validation' / 'editorial-works.json').write_text(json.dumps({'works': [work]}), encoding='utf-8')
    (tmp_path / 'validation' / 'profile.json').write_text(json.dumps({'event_elements': ['note', 'chord', 'rest', 'tie']}), encoding='utf-8')
    return mei


def run_lint(lint, tmp_path, argv):
    original = lint.ROOT
    lint.ROOT = tmp_path
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            code = lint.main(argv)
    finally:
        lint.ROOT = original
    return (0 if code is None else code), buf.getvalue()


def all_rows(path):
    with path.open(newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def rows_for(path, check):
    return [r for r in all_rows(path) if r['check'] == check]


def test_organ_staff_ranges_and_lint_mei_path(lint, tmp_path):
    score_def = (
        '<scoreDef><staffGrp>'
        '<staffDef n="1" lines="5"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>'
        '<staffDef n="2" lines="5"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>'
        '</staffGrp></scoreDef>'
    )
    body = '''<section><measure n="1" xml:id="m1">
<staff n="1"><layer n="1">
  <note xml:id="u_ok" dur="1" oct="4" pname="a" />
  <note xml:id="u_low" dur="1" oct="2" pname="e" />
</layer></staff>
<staff n="2"><layer n="1">
  <note xml:id="l_ok_hi" dur="1" oct="5" pname="g" />
  <note xml:id="l_too_low" dur="1" oct="1" pname="e" />
</layer></staff>
</measure></section>'''
    mei = tmp_path / 'organ_page.mei'
    mei.write_text(wrap(score_def, body), encoding='utf-8')

    page_rows = lint.lint_mei_path(mei, page_mode=True)
    checks = {(r['check'], r['xml_ids']) for r in page_rows}
    assert ('out_of_range', 'u_low') in checks
    assert ('out_of_range', 'l_too_low') in checks
    assert ('out_of_range', 'u_ok') not in checks
    assert ('out_of_range', 'l_ok_hi') not in checks
    # page_mode=True suppresses work_end_barline on standalone non-final pages.
    assert not any(r['check'] == 'work_end_barline' for r in page_rows)

    work_rows = lint.lint_mei_path(mei, page_mode=False)
    assert any(r['check'] == 'work_end_barline' for r in work_rows)


def test_tie_chain_reports_every_stale_note(lint, tmp_path):
    body = '''<section>
<measure n="1" xml:id="m1">
<staff n="1"><layer n="1">
<note xml:id="t1" dur="4" oct="4" pname="c" accid.ges="s" tie="i" />
</layer></staff>
<tie startid="#t1" endid="#t2" />
</measure>
<measure n="2" xml:id="m2" right="end">
<staff n="1"><layer n="1">
<note xml:id="t2" dur="4" oct="4" pname="c" accid.ges="s" tie="m" />
<note xml:id="t3" dur="4" oct="4" pname="c" accid.ges="s" tie="t" />
</layer></staff>
<tie startid="#t2" endid="#t3" />
</measure>
</section>'''
    prepare(tmp_path, C_MAJOR, body)
    out = tmp_path / 'out.csv'
    code, printed = run_lint(lint, tmp_path, ['--manifest', 'validation/editorial-works.json', '--out', str(out)])
    assert code == 0, printed
    rows = rows_for(out, 'accid_ges_mismatch')
    assert {r['xml_ids'] for r in rows} == {'t1', 't2', 't3'}


def test_held_vs_moving_accidental_clash(lint, tmp_path):
    score_def = (
        '<scoreDef><staffGrp>'
        '<staffDef n="1" lines="5"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>'
        '<staffDef n="2" lines="5"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>'
        '</staffGrp></scoreDef>'
    )
    body = '''<section><measure n="1" xml:id="m1" right="end">
<staff n="1"><layer n="1">
<note xml:id="s1a" dur="4" oct="4" pname="e" />
<note xml:id="s1b" dur="4" oct="4" pname="c" accid="s" />
<note xml:id="s1c" dur="2" oct="4" pname="f" />
</layer></staff>
<staff n="2"><layer n="1">
<note xml:id="s2a" dur="2" oct="3" pname="c" />
<note xml:id="s2b" dur="2" oct="3" pname="f" accid="s" />
</layer></staff>
</measure></section>'''
    prepare(tmp_path, score_def, body)
    out = tmp_path / 'out.csv'
    code, printed = run_lint(lint, tmp_path, ['--manifest', 'validation/editorial-works.json', '--out', str(out)])
    assert code == 0, printed
    held = rows_for(out, 'accidental_clash_held')
    assert len(held) == 1
    assert set(held[0]['xml_ids'].split()) == {'s1b', 's2a'}
    simul = rows_for(out, 'accidental_clash')
    assert len(simul) == 1
    assert set(simul[0]['xml_ids'].split()) == {'s1c', 's2b'}


def test_tie_pitch_mismatch_detected(lint, tmp_path):
    body = '''<section><measure n="1" xml:id="m1" right="end">
<staff n="1"><layer n="1">
<note xml:id="n1" dur="2" oct="4" pname="c" />
<note xml:id="n2" dur="2" oct="4" pname="d" />
</layer></staff>
<tie xml:id="t1" startid="#n1" endid="#n2" />
</measure></section>'''
    prepare(tmp_path, C_MAJOR, body)
    out = tmp_path / 'out.csv'
    code, _ = run_lint(lint, tmp_path, ['--manifest', 'validation/editorial-works.json', '--out', str(out)])
    assert code == 0
    rows = rows_for(out, 'tie_pitch_mismatch')
    assert len(rows) == 1
    assert set(rows[0]['xml_ids'].split()) == {'t1', 'n1', 'n2'}
