from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module():
    spec = importlib.util.spec_from_file_location('ddt_build_site', ROOT / 'scripts/build_site.py')
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def test_site_index_builds_with_keyboard_player_assets(tmp_path):
    out = tmp_path / '_site'
    index = module().build(out)
    works = index['works']
    assert works[0]['key'] == 'part1_01_wir_glaeuben_all'
    assert works[0]['catalogue'] == 'SSWV 102'
    assert json.loads((out / 'works.json').read_text(encoding='utf-8')) == index
    for name in ('index.html', 'viewer.css', 'viewer.js', 'player.js', 'sound-choice.js', 'tempo-map.js'):
        assert (out / name).read_bytes() == (ROOT / 'site' / name).read_bytes()


def test_build_refuses_to_empty_the_repository_or_its_folders(monkeypatch):
    m = module()

    def refuse(path):
        raise AssertionError(f'would delete {path}')

    monkeypatch.setattr(m.shutil, 'rmtree', refuse)
    for out in (ROOT, ROOT.parent, ROOT / 'site', ROOT / '01_scheidt_tabulatura_nova_final'):
        monkeypatch.setattr('sys.argv', ['build_site.py', str(out)])
        assert m.main() == 1


def test_build_rejects_unknown_listed_work_or_page_mismatch(tmp_path, monkeypatch):
    m = module()
    fake_list = tmp_path / 'editorial-works.json'
    fake_list.write_text(json.dumps({
        'works': [{'key': 'unknown_work', 'file': 'x.mei', 'printed_page_range': {'from': '1', 'to': '2'}, 'editorial_status': 'combined'}],
    }), encoding='utf-8')
    monkeypatch.setattr(m, 'WORK_LIST', str(fake_list))
    with pytest.raises(SystemExit, match='unknown_work'):
        m.build(tmp_path / 'a')


def test_extract_work_parts_matches_verovio_midi_channels_and_programs(tmp_path):
    """Verify build_site derives exact MIDI channels/programs matching Verovio renderToMIDI()."""
    import base64
    import io
    import mido
    import verovio

    m = module()
    fixture = ROOT / 'tests/fixtures/publication_profile.mei'
    parts = m.extract_work_parts(fixture, {'1': 'organ_upper', '2': 'organ_lower'})
    assert parts == [
        {'role': 'organ_upper', 'label': 'Upper staff (R.H.)', 'channel': 0, 'program': 19},
        {'role': 'organ_lower', 'label': 'Lower staff (L.H.)', 'channel': 1, 'program': 19},
    ]

    # Confirm Verovio renderToMIDI emits exact matching channels & GM programs for site/player.js!
    tk = verovio.toolkit()
    assert tk.loadFile(str(fixture))
    mid = mido.MidiFile(file=io.BytesIO(base64.b64decode(tk.renderToMIDI())))
    emitted = {}
    for tr in mid.tracks:
        progs = [msg.program for msg in tr if msg.type == 'program_change']
        chans = {msg.channel for msg in tr if msg.type == 'note_on' and msg.velocity > 0}
        for ch in chans:
            emitted[ch] = progs[-1] if progs else 0
    assert emitted == {p['channel']: p['program'] for p in parts}

    # Without <instrDef>, Verovio defaults both staves to channel 0 program 0; extract_work_parts matches!
    no_instr = tmp_path / 'no_instr.mei'
    no_instr.write_text(
        '\n'.join(l for l in fixture.read_text(encoding='utf-8').splitlines() if '<instrDef' not in l),
        encoding='utf-8',
    )
    fallback_parts = m.extract_work_parts(no_instr, {'1': 'organ_upper', '2': 'organ_lower'})
    assert fallback_parts == [{'role': 'organ_upper', 'label': 'Organ / Keyboard', 'channel': 0, 'program': 0}]


def test_site_works_json_parity_and_doc_field_stripping(tmp_path):
    catalog = json.loads((ROOT / 'validation/site-works.json').read_text(encoding='utf-8'))
    assert catalog['format_version'] == 1
    assert len(catalog['works']) == 57
    m = module()
    assert len(m.WORKS) == 57
    assert [w['key'] for w in m.WORKS] == [w['key'] for w in catalog['works']]
    out = tmp_path / '_site'
    index = m.build(out)
    assert len(index['works']) == 57
    assert sum('mei' in w for w in index['works']) == 57
    for work in index['works']:
        for banned in ('readme_note', 'readme_title', 'part_key', 'staff_roles'):
            assert banned not in work


def test_build_site_reloads_catalog_and_honors_monkeypatched_works(tmp_path, monkeypatch):
    import shutil

    m = module()
    repo = tmp_path / 'repo'
    (repo / 'validation').mkdir(parents=True)
    (repo / 'site').mkdir()
    shutil.copyfile(ROOT / 'validation/site-works.json', repo / 'validation/site-works.json')
    shutil.copyfile(ROOT / 'validation/editorial-works.json', repo / 'validation/editorial-works.json')
    (repo / '01_scheidt_tabulatura_nova_final').symlink_to(ROOT / '01_scheidt_tabulatura_nova_final')
    for name in m.SITE_FILES:
        shutil.copyfile(ROOT / 'site' / name, repo / 'site' / name)
    monkeypatch.setattr(m, 'ROOT', repo)
    monkeypatch.setattr(m, 'SITE_CATALOG', 'validation/site-works.json')
    monkeypatch.setattr(m, 'WORK_LIST', 'validation/editorial-works.json')
    first = m.build(tmp_path / 'out_before', root=repo)
    catalog = repo / 'validation/site-works.json'
    data = json.loads(catalog.read_text(encoding='utf-8'))
    original_title = first['works'][0]['title']
    data['works'][0]['title'] = 'Reloaded Title'
    catalog.write_text(json.dumps(data), encoding='utf-8')
    reloaded = m.build(tmp_path / 'out_after', root=repo)
    assert reloaded['works'][0]['title'] == 'Reloaded Title'
    assert reloaded['works'][0]['title'] != original_title

    monkeypatched = [{'key': 'only', 'id': 'only', 'label': 'X', 'composer': 'C', 'title': 'T',
                      'catalogue': 'SSWV 1', 'pages': {'from': '1', 'to': '1'}, 'parts': []}]
    monkeypatch.setattr(m, 'WORKS', monkeypatched)
    fake_list = tmp_path / 'editorial-works.json'
    fake_list.write_text(json.dumps({'works': []}), encoding='utf-8')
    monkeypatch.setattr(m, 'WORK_LIST', str(fake_list))
    index = m.build(tmp_path / 'out_monkey')
    assert index['works'][0]['key'] == 'only'


def test_standalone_build_site_copy_loads_catalog_via_fallback(tmp_path):
    import shutil
    import subprocess
    import sys
    repo = tmp_path / 'repo'
    (repo / 'scripts').mkdir(parents=True)
    (repo / 'validation').mkdir()
    (repo / 'site').mkdir()
    shutil.copyfile(ROOT / 'scripts/build_site.py', repo / 'scripts/build_site.py')
    shutil.copyfile(ROOT / 'validation/site-works.json', repo / 'validation/site-works.json')
    shutil.copyfile(ROOT / 'validation/editorial-works.json', repo / 'validation/editorial-works.json')
    for name in ('index.html', 'viewer.css', 'viewer.js', 'player.js', 'sound-choice.js', 'tempo-map.js'):
        shutil.copyfile(ROOT / 'site' / name, repo / 'site' / name)
    # MEI files are resolved relative to the standalone copy's ROOT.
    (repo / '01_scheidt_tabulatura_nova_final').symlink_to(ROOT / '01_scheidt_tabulatura_nova_final')
    proc = subprocess.run(
        [sys.executable, str(repo / 'scripts/build_site.py'), str(tmp_path / '_site')],
        cwd=str(repo), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    works = json.loads((tmp_path / '_site' / 'works.json').read_text(encoding='utf-8'))['works']
    assert len(works) == 57
    assert all('readme_note' not in w for w in works)


def test_site_catalog_rejects_duplicate_ids_and_json_keys(tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / 'scripts'))
    from edition_pipeline.site_catalog import load_site_works, upsert_site_work

    catalog = tmp_path / 'site-works.json'
    catalog.write_text((ROOT / 'validation/site-works.json').read_text(encoding='utf-8'), encoding='utf-8')
    with pytest.raises(ValueError, match='already used'):
        upsert_site_work(
            catalog, work_key='other', work_id='part1_01', label='X', composer='C', title='T',
            catalogue='SSWV 1', printed_from='1', printed_to='1',
            staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
        )
    upsert_site_work(
        catalog, work_key='part1_01_wir_glaeuben_all', work_id='part1_01', label='Part I, No. 1',
        composer='Samuel Scheidt', title='Updated', catalogue='SSWV 102', printed_from='5', printed_to='10',
        staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
    )
    with pytest.raises(ValueError, match='already used'):
        upsert_site_work(
            catalog, work_key='part1_01_wir_glaeuben_all', work_id='part1_02', label='Part I, No. 1',
            composer='Samuel Scheidt', title='Updated', catalogue='SSWV 102', printed_from='5', printed_to='10',
            staff_roles={'1': 'organ_upper', '2': 'organ_lower'},
        )
    catalog.write_text('{"format_version": 1, "works": [], "works": []}', encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate JSON key'):
        load_site_works(catalog)
