"""Raw file fingerprints and whitespace-aware MEI comparisons."""
from __future__ import annotations

import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from xml.dom import Node, minidom

XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
_GROUPS = ("note", "rest", "mRest", "annot", "tie", "slur", "beam", "tuplet", "clef", "measure", "other")
_MIXED_CONTENT = {"annot", "dir", "syl", "changeDesc"}
_XML_MARKUP = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>", re.S)
_MODEL_PI = re.compile(r"<\?xml-model(?=\s|\?>)")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_json(value) -> str:
    return sha256_text(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def normalize_repo_path(path: Path | str, root: Path | str) -> str:
    """Use lexical repo paths so linked run directories retain their local identity."""
    root = Path(os.path.abspath(root))
    path = Path(path)
    path = Path(os.path.abspath(root / path))
    if path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    run_link = root / "validation/runs"
    if run_link.is_symlink() and path.is_relative_to(run_link.resolve()):
        return (Path("validation/runs") / path.relative_to(run_link.resolve())).as_posix()
    return path.as_posix()


def extract_xml_model_pis(xml: str | bytes) -> list[str]:
    if isinstance(xml, bytes):
        xml = xml.decode("utf-8-sig")
    return [match[0] for match in _XML_MARKUP.finditer(xml) if _MODEL_PI.match(match[0])]


def canonicalize_mei_xml(xml: str | bytes) -> str:
    """Normalize structural indentation and XML syntax, retaining text, comments and model PIs."""
    pis = iter(extract_xml_model_pis(xml))
    with minidom.parseString(xml) as document:
        def clean(node, preserve=False, mixed=False):
            space = node.getAttributeNS("http://www.w3.org/XML/1998/namespace", "space")
            preserve = space == "preserve" or (preserve and space != "default")
            mixed = mixed or node.localName in _MIXED_CONTENT
            children = list(node.childNodes)
            text_nodes = (Node.TEXT_NODE, Node.CDATA_SECTION_NODE)
            formatting = (
                not (preserve or mixed)
                and any(child.nodeType == Node.ELEMENT_NODE for child in children)
                and not any(child.nodeType in text_nodes and child.data.strip() for child in children)
            )
            for child in children:
                if child.nodeType == Node.ELEMENT_NODE:
                    clean(child, preserve, mixed)
                elif formatting and child.nodeType in text_nodes and not child.data.strip():
                    node.removeChild(child)
                    child.unlink()

        clean(document.documentElement)
        canonical = ET.canonicalize(document.toxml(), with_comments=True, strip_text=False)
    return _XML_MARKUP.sub(lambda m: next(pis) if _MODEL_PI.match(m[0]) else m[0], canonical)


def _element_records(xml: str) -> dict:
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    root = ET.fromstring(xml, parser)
    records = {}

    def visit(element, key, parent, measure, annotation=None):
        if element.tag is ET.Comment:
            tag = "#comment"
        elif element.tag is ET.ProcessingInstruction:
            tag = "#pi"
        else:
            tag = element.tag.rsplit("}", 1)[-1]
        if tag == "annot":
            annotation = element.get(XML_ID) or key
        if tag == "measure":
            measure = element.get(XML_ID) or element.get("n")
        order = []
        counts = Counter()
        for child in element:
            child_tag = child.tag if isinstance(child.tag, str) else child.tag.__name__
            counts[child_tag] += 1
            child_key = child.get(XML_ID) or f"{key}/{child_tag}[{counts[child_tag]}]"
            if child_key in records:
                child_key = f"{key}/{child_tag}[{counts[child_tag]}]"
            order.append(child_key)
            visit(child, child_key, key, measure, annotation)
        records[key] = {
            "tag": tag, "name": element.tag if isinstance(element.tag, str) else tag,
            "xml_id": element.get(XML_ID), "measure_id": measure, "parent": parent, "annotation": annotation,
            "attributes": element.attrib, "text": element.text, "tail": element.tail,
            "children": order,
        }

    visit(root, root.get(XML_ID) or "/", None, None)
    return records


def diff_mei_elements(expected_xml: str | bytes, actual_xml: str | bytes) -> dict[str, list[dict]]:
    """Compare elements by xml:id, falling back to parent/tag position for anonymous nodes."""
    expected = canonicalize_mei_xml(expected_xml)
    actual = canonicalize_mei_xml(actual_xml)
    diffs: dict[str, list[dict]] = {tag: [] for tag in _GROUPS}
    if expected == actual:
        return diffs

    expected_pis, actual_pis = map(extract_xml_model_pis, (expected_xml, actual_xml))
    if expected_pis != actual_pis:
        diffs["other"].append({"kind": "xml-model", "expected": expected_pis, "actual": actual_pis})

    before, after = map(_element_records, (expected, actual))
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        element = old or new
        tag = element["tag"]
        diff = {"tag": tag, "path": key, "xml_id": element["xml_id"], "measure_id": element["measure_id"]}
        if old is None or new is None:
            diff.update(kind="removed" if new is None else "added",
                        expected=old, actual=new)
        else:
            changes = {}
            for field in ("name", "parent", "attributes", "text", "tail"):
                if old[field] != new[field]:
                    changes[field] = {"expected": old[field], "actual": new[field]}
            common = set(old["children"]).intersection(new["children"])
            old_order = [child for child in old["children"] if child in common]
            new_order = [child for child in new["children"] if child in common]
            if old_order != new_order:
                changes["children"] = {"expected": old_order, "actual": new_order}
            if not changes:
                continue
            diff.update(kind="changed", changes=changes)
        group = tag if tag in diffs else "other"
        if group == "other" and element["annotation"] is not None:
            diff["annotation_id"] = element["annotation"]
            group = "annot"
        diffs[group].append(diff)

    if not any(diffs.values()):
        diffs["other"].append({"kind": "document_markup"})
    return diffs
