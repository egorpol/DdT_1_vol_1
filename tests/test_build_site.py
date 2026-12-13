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
