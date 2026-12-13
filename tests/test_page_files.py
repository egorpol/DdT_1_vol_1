"""XML smoke tests for the BSB page-level MEI files in 01_scheidt_tabulatura_nova_bsb00023110."""
from __future__ import annotations

import re
from pathlib import Path

from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
PAGE_DIR = ROOT / '01_scheidt_tabulatura_nova_bsb00023110'
MEI_NS = 'http://www.music-encoding.org/ns/mei'
M = f'{{{MEI_NS}}}'
XID = '{http://www.w3.org/XML/1998/namespace}id'

_NAME_START = (
    r'A-Za-z_'
    r'\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF'
    r'\u0370-\u037D\u037F-\u1FFF\u200C-\u200D\u2070-\u218F'
    r'\u2C00-\u2FEF\u3001-\uD7FF\uF900-\uFDCF\uFDF0-\uFFFD'
    r'\U00010000-\U000EFFFF'
)
_NAME_CHAR = _NAME_START + r'\-\.0-9\u00B7\u0300-\u036F\u203F-\u2040'
NCNAME_RE = re.compile(f'\\A[{_NAME_START}][{_NAME_CHAR}]*\\Z')


def facs_zone_page_files() -> list[Path]:
    return sorted(PAGE_DIR.glob('*_facs_zones.mei'))


def all_page_files() -> list[Path]:
    return sorted(PAGE_DIR.glob('*.mei'))


def check_page_structure(path: Path, *, require_surface: bool = True) -> list[str]:
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    try:
        tree = etree.parse(str(path), etree.XMLParser(collect_ids=False))
    except etree.XMLSyntaxError as exc:
        return [f'{rel}: XML syntax error: {exc}']
    root = tree.getroot()
    errors: list[str] = []
    if root.tag != M + 'mei':
        errors.append(f'{rel}: unexpected root tag {root.tag!r}')
    if root.find(M + 'music') is None:
        errors.append(f'{rel}: missing <music>')
    if require_surface:
        if root.find(f'.//{M}section') is None:
            errors.append(f'{rel}: missing <section>')
        surfaces = root.findall(f'.//{M}surface')
        if len(surfaces) != 1:
            errors.append(f'{rel}: expected 1 <surface>, found {len(surfaces)}')
    return errors


def check_page_xml_ids(path: Path) -> list[str]:
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    errors: list[str] = []
    try:
        etree.parse(str(path))
    except etree.XMLSyntaxError as exc:
        errors.append(f'{rel}: strict XML parse failed: {exc}')
    try:
        tree = etree.parse(str(path), etree.XMLParser(collect_ids=False))
    except etree.XMLSyntaxError:
        return errors
    seen: set[str] = set()
    for el in tree.iter():
        if not isinstance(el.tag, str):
            continue
        xid = el.get(XID)
        if xid is None:
            continue
        tag = etree.QName(el).localname
        if not NCNAME_RE.fullmatch(xid):
            errors.append(f'{rel}:{el.sourceline} {tag}/@xml:id={xid!r} is not a valid NCName')
        if xid in seen:
            errors.append(f'{rel}:{el.sourceline} duplicate xml:id={xid!r} on <{tag}>')
        seen.add(xid)
    return errors


def test_source_corpus_counts():
    assert len(facs_zone_page_files()) == 199
    assert len(all_page_files()) == 418
    assert len(list(PAGE_DIR.glob('*_measure_annotations.xml'))) == 211


def test_facs_zone_pages_are_well_formed_mei():
    errors = [err for path in facs_zone_page_files() for err in check_page_structure(path, require_surface=True)]
    assert not errors, '\n'.join(errors[:20])


def test_all_page_files_have_valid_unique_xml_ids():
    errors = [err for path in all_page_files() for err in check_page_xml_ids(path)]
    assert not errors, '\n'.join(errors[:20])
