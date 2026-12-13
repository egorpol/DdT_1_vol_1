"""No MEI attribute value may start or end with whitespace."""
from __future__ import annotations

from pathlib import Path

from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
PAGE_DIR = ROOT / '01_scheidt_tabulatura_nova_bsb00023110'
FINAL_DIR = ROOT / '01_scheidt_tabulatura_nova_final'


def corpus_mei_files() -> list[Path]:
    files = sorted(PAGE_DIR.glob('*.mei')) + sorted(FINAL_DIR.glob('*.mei'))
    files.append(ROOT / 'tests/fixtures/publication_profile.mei')
    return [p for p in files if p.is_file()]


def edge_whitespace(path: Path) -> list[str]:
    tree = etree.parse(str(path), etree.XMLParser(collect_ids=False))
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    return [
        f'{rel}:{el.sourceline} {etree.QName(el).localname}/@{etree.QName(name).localname}={value!r}'
        for el in tree.iter()
        if isinstance(el.tag, str)
        for name, value in el.attrib.items()
        if value != value.strip()
    ]


def test_corpus_mei_files_are_found():
    files = corpus_mei_files()
    assert len(files) >= 419


def test_no_attribute_value_has_edge_whitespace():
    problems = [p for path in corpus_mei_files() for p in edge_whitespace(path)]
    assert not problems, '\n'.join(problems[:20])


def test_edge_whitespace_is_detected(tmp_path):
    sample = tmp_path / 'sample.mei'
    sample.write_text(
        '<mei xmlns="http://www.music-encoding.org/ns/mei">'
        '<note xml:id=" n1" accid="f " dur.ppq="9\t" pname="e"/></mei>',
        encoding='utf-8',
    )
    found = edge_whitespace(sample)
    assert len(found) == 3, found
    assert any("@accid='f '" in line for line in found)
