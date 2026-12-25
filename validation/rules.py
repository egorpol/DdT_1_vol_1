"""Edition policy. All rules here belong to DdT; no composer assumptions in CAMAT."""
from __future__ import annotations

import hashlib
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit, unquote

MEI = 'http://www.music-encoding.org/ns/mei'
ID = '{http://www.w3.org/XML/1998/namespace}id'
NS = {'m': MEI}

_MEASURE = f'{{{MEI}}}measure'
_LAYER = f'{{{MEI}}}layer'
_STAFF = f'{{{MEI}}}staff'
_STAFF_DEF = f'{{{MEI}}}staffDef'
_SECTION = f'{{{MEI}}}section'
_MDIV = f'{{{MEI}}}mdiv'
_MREST = f'{{{MEI}}}mRest'
_TIMED_EVENTS = {f'{{{MEI}}}{name}' for name in ('note', 'rest', 'chord', 'space', 'mRest', 'mSpace')}
_DURATION_CHECKS = {'layer_duration_underfull', 'layer_duration_overfull'}
_BSB_IMAGE_PAGE = re.compile(r'bsb\d+_(\d+)')

_PITCH_NAME = r"[a-g][♯♭#bn]?[0-8]\b"
_STAFF_DISTANCE = (r"(?:steps?|seconds?|thirds?|fourths?|fifths?|sixths?|sevenths?|octaves?|"
                   r"staff positions?|(?:ledger |staff )?lines?|spaces?|semitones?|tones?)")
_PRINT_CLAIM = re.compile(
    r"\b(?:"
    r"clef[ -](?:position[ -])?(?:slip|error|fault)"
    r"|(?:misaligned|misplaced|offset)\s+(?:the\s+(?:noteheads?|notes?|longas?|breves?)\s+)?vertically"
    r"|vertically\s+(?:misaligned|misplaced|offset)"
    r"|(?:too|slightly|engraved|printed)\s+(?:high|low)\b"
    rf"|{_STAFF_DISTANCE}\s+(?:higher|lower|high|low)\b"
    rf"|(?:an?|one|two|three|\d+)\s+(?:diatonic\s+)?{_STAFF_DISTANCE}\s+(?:above|below)\b"
    r"|(?:wrong|incorrect)\s+(?:pitch(?: height)?|vertical position|staff position|engraving height)\b"
    r"|pitch\s+(?:error|misprint|fault)\b[^.;]{0,40}\b(?:print|edition|source|engraving)\b"
    rf"|misprint\b[^.;]{{0,100}}\b{_PITCH_NAME}\s+should\s+(?:read|be)\s+{_PITCH_NAME}"
    rf"|(?:print|edition|source)\s+(?:shows|reads|has)\s+{_PITCH_NAME}\s+where\b"
    rf"[^.;]{{0,45}}\b(?:requires?|calls? for|expects?)\s+{_PITCH_NAME}"
    r"|(?:engraved|printed|set)\s+(?:on|in|at|as)\s+(?:the\s+)?"
    r"(?:pitch\s+)?(?:[a-g][♯♭#bn]?[0-8]\b|(?:staff\s+)?(?:space|line)\s+\d+\b"
    r"|(?:first|second|third|fourth|fifth|top|bottom)\s+(?:staff\s+)?(?:space|line)\b)"
    r"[^.;]{0,100}\b(?:rather than|instead of|where\s+[^.;]{0,30}\s+should)\b"
    r")", re.IGNORECASE,
)
_REST_PLACEMENT = re.compile(
    r"\brest(?:[- ](?:punch|glyph|symbol))?\s+(?:is\s+)?"
    r"(?:sits?|hangs?|engraved|printed|placed)\s+(?:(?:too|slightly)\s+)?"
    rf"(?:(?:an?|one|two|three|\d+)\s+(?:diatonic\s+)?{_STAFF_DISTANCE}\s+)?"
    r"(?:higher|lower|high|low|above|below)\b",
    re.IGNORECASE,
)


def text(element):
    return ' '.join(''.join(element.itertext()).split()) if element is not None else ''


def find(root, path):
    return root.find('/'.join('m:' + part for part in path.split('/')), NS)


def reviewed(review, digest):
    if not isinstance(review, dict) or not review.get('reviewer') or review.get('input_sha256') != digest:
        return False
    try:
        return date.fromisoformat(review.get('date', '')) <= date.today()
    except (TypeError, ValueError):
        return False


def unverified_print_claims(root, work, digest):
    """Yield source-pitch claims without local human or measured evidence."""
    music = root.find('m:music', NS)
    if music is None:
        return
    automated = {'resp.ai_loop', 'resp.camat'}
    human = {'#' + node.get(ID) for node in root.iter(f'{{{MEI}}}respStmt')
             if node.get(ID) and node.get(ID) not in automated}
    for annotation in music.findall('.//m:annot[@type="editorial"][@label="encoding-note"]', NS):
        if not _PRINT_CLAIM.search(_REST_PLACEMENT.sub(' ', text(annotation))):
            continue
        if human.intersection(annotation.get('resp', '').split()):
            continue
        aid = annotation.get(ID)
        if reviewed((work.get('annotation_reviews') or {}).get(aid), digest):
            continue
        evidence = (work.get('annotation_optical_evidence') or {}).get(aid)
        if (isinstance(evidence, dict) and evidence.get('input_sha256') == digest
                and evidence.get('verified') is True
                and any(type(value) is int or (type(value) is float and math.isfinite(value))
                        for key, value in evidence.items()
                        if key in {'score', 'position', 'measured_score', 'measured_position',
                                   'encoded_pos', 'best_pos', 'best_pos_score'})):
            continue
        yield annotation


def _finding_path(value, root_dir):
    """Resolve either a corpus-relative path or CAMAT's absolute path."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return (root_dir / value).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _is_http_url(target):
    if not target.startswith(('https://', 'http://')) or any(char.isspace() for char in target):
        return False
    try:
        return bool(urlsplit(target).hostname)
    except ValueError:
        return False


def _primary_iiif_canvas_surface(surfaces, xml_id, prefix):
    matches = surfaces.get(xml_id, [])
    if len(matches) != 1 or not isinstance(prefix, str) or not prefix.startswith(('https://', 'http://')):
        return False
    surface = matches[0]
    tokens = surface.get('corresp', '').split()
    if len(tokens) != 1 or tokens[0].startswith('#') or not tokens[0].startswith(prefix):
        return False
    suffix = tokens[0][len(prefix):]
    if not suffix.isascii() or not suffix.isdigit():
        return False
    targets = [graphic.get('target', '') for graphic in surface.findall('m:graphic', NS)]
    try:
        page = int(suffix)
        return (page > 0 and any(_is_http_url(target) for target in targets)
                and all(int(image_page) == page for target in targets
                        for image_page in _BSB_IMAGE_PAGE.findall(target)))
    except ValueError:
        return False


def partition_schematron_warnings(findings, *, works, root_dir, profile, schema_sha256):
    """Return waived rows, unwaived rows and counts by waiver ID, leaving findings intact."""
    works_by_path = {_finding_path(work['file'], root_dir): work for work in works}
    waivers = [waiver for waiver in (profile.get('schematron_warning_waivers') or [])
               if schema_sha256 and waiver.get('schema_sha256') == schema_sha256
               and waiver.get('predicate') == 'primary_iiif_canvas_surface'
               and waiver.get('context_suffix')]
    surface_cache = {}
    waived, unwaived = [], []
    counts = Counter()
    for row in findings:
        if row.get('category') != 'schematron' or row.get('severity') != 'warning':
            continue
        xml_id = row.get('xml_id')
        path = _finding_path(row.get('file'), root_dir)
        work = works_by_path.get(path) if path is not None else None
        if not isinstance(xml_id, str) or not xml_id or work is None:
            unwaived.append(row)
            continue
        for waiver in waivers:
            suffix = waiver['context_suffix']
            if (any(row.get(field) != waiver.get(field) for field in ('check', 'element', 'expected'))
                    or not str(row.get('context') or '').endswith(suffix)
                    or not str(row.get('actual') or '').endswith(suffix)):
                continue
            if path not in surface_cache:
                surfaces = surface_cache[path] = defaultdict(list)
                try:
                    root = ET.parse(path).getroot()
                except (OSError, ET.ParseError):
                    pass
                else:
                    for surface in root.findall('m:music/m:facsimile/m:surface', NS):
                        surfaces[surface.get(ID)].append(surface)
            if _primary_iiif_canvas_surface(surface_cache[path], xml_id, work.get('primary_canvas_prefix')):
                waived.append(row)
                counts[waiver['id']] += 1
                break
        else:
            unwaived.append(row)
    return waived, unwaived, counts


def _ancestor(element, parents, tags):
    while element is not None and element.tag not in tags:
        element = parents.get(element)
    return element


def _duration_location(row, ids, measures_by_number, parents):
    elements = ids.get(row.get('xml_id'), [])
    if elements:
        if len(elements) != 1:
            return None, None
        element = elements[0]
        layer = element if element.tag == _LAYER else None
        return _ancestor(element, parents, {_MEASURE}), layer

    number = row.get('measure_n')
    measures = measures_by_number.get(str(number), []) if number not in (None, '') else []
    if len(measures) != 1:
        return None, None
    measure = measures[0]
    staff_n, layer_n = row.get('staff_n'), row.get('layer_n')
    layers = []
    for layer in measure.iter(_LAYER):
        staff = _ancestor(layer, parents, {_STAFF})
        if staff_n not in (None, '') and (staff is None or staff.get('n') != str(staff_n)):
            continue
        if layer_n in (None, '') or layer.get('n') == str(layer_n):
            layers.append(layer)
    return measure, layers[0] if len(layers) == 1 else None


def _uniform_durations(measure, diagnostics, *, ignore_mrests=False):
    layers = set(measure.iter(_LAYER))
    mrest_layers = {layer for layer in layers
                    if [event.tag for event in layer.iter() if event.tag in _TIMED_EVENTS] == [_MREST]}
    if ignore_mrests:
        diagnostics = [(layer, row) for layer, row in diagnostics if layer not in mrest_layers]
    flagged_layers = {layer for layer, _ in diagnostics}
    if None in flagged_layers or not (layers - mrest_layers) <= flagged_layers:
        return None
    try:
        durations = {(Fraction(row['actual']), Fraction(row['expected'])) for _, row in diagnostics}
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return durations.pop() if len(durations) == 1 else None


def _declares_meter(score_def):
    return (any(node.tag in {f'{{{MEI}}}meterSig', f'{{{MEI}}}meterSigGrp'} for node in score_def.iter())
            or any(attr.startswith('meter.') for node in (score_def, *score_def.iter(_STAFF_DEF))
                   for attr in node.attrib))


def _adjacent_measure(measure, parents, *, following):
    section = parents.get(measure)
    if section is None or section.tag != _SECTION:
        return None, False
    siblings = list(section)
    index = siblings.index(measure)
    intervening = siblings[index + 1:] if following else reversed(siblings[:index])
    meter_change = False
    for sibling in intervening:
        if sibling.tag == _MEASURE:
            return sibling, meter_change
        if (sibling.tag in {f'{{{MEI}}}ending', f'{{{MEI}}}section', f'{{{MEI}}}expansion'}
                or sibling.find(f'.//{_MEASURE}') is not None):
            return None, False
        if sibling.tag == f'{{{MEI}}}scoreDef' and _declares_meter(sibling):
            meter_change = True
    return None, False


def _complementary(first, second):
    if first is None or second is None:
        return False
    first_actual, expected = first
    second_actual, second_expected = second
    return expected == second_expected and first_actual + second_actual == expected


def duration_disposition_rows(work, *, root_dir, findings, profile, mode, musical_diagnostics_ran):
    """Check CAMAT duration findings and the justification for each non-metrical bar."""
    path = (root_dir / work['file']).resolve()
    duration_findings = [row for row in findings if row.get('check') in _DURATION_CHECKS
                         and _finding_path(row.get('file'), root_dir) == path]
    if not musical_diagnostics_ran and not duration_findings:
        return []

    rows = []
    severity = 'error' if mode == 'release' else 'warning'

    def add(check, message, **location):
        rows.append({**location, 'severity': severity, 'category': 'ddt_publication',
                     'origin': profile['id'], 'check': 'ddt.' + check,
                     'file': work['file'], 'message': message})

    try:
        music = ET.parse(path).getroot().find('m:music', NS)
    except (OSError, ET.ParseError):
        music = None  # The edition pass reports missing or malformed input.
    elements = list(music.iter()) if music is not None else []
    parents = {child: parent for parent in elements for child in parent}
    ids, measures_by_number = defaultdict(list), defaultdict(list)
    partial_measures = []
    for element in elements:
        if element.get(ID):
            ids[element.get(ID)].append(element)
        if element.tag == _MEASURE:
            measures_by_number[element.get('n')].append(element)
            if element.get('metcon') == 'false':
                partial_measures.append(element)

    findings_by_measure = defaultdict(list)
    for row in duration_findings:
        measure, layer = _duration_location(row, ids, measures_by_number, parents)
        if measure is not None and measure.get('metcon') == 'false':
            findings_by_measure[measure].append((layer, row))
        else:
            add('duration_mismatch', f"{row['check']} has no enclosing measure with metcon=\"false\".",
                **{field: row[field] for field in ('xml_id', 'element', 'measure_n', 'staff_n',
                                                   'layer_n', 'actual', 'expected') if field in row})
    if not partial_measures:
        return rows

    encoding_notes = {target for annotation in music.findall('.//m:annot[@type="editorial"][@label="encoding-note"]', NS)
                      for target in annotation.get('plist', '').split()}
    uniform = {measure: _uniform_durations(measure, findings_by_measure[measure])
               for measure in partial_measures}
    for measure in partial_measures:
        xml_id = measure.get(ID, '')
        location = {'xml_id': xml_id, 'element': 'measure', 'measure_n': measure.get('n', '')}
        stale = musical_diagnostics_ran and not findings_by_measure[measure]
        if stale:
            add('metcon_stale', 'Measure carries metcon="false" with no layer duration mismatch.', **location)

        right = measure.get('right')
        following, meter_change = _adjacent_measure(measure, parents, following=True)
        durations = uniform[measure]
        if right == 'invis' and following is not None:
            if following.get('metcon') != 'false':
                add('metcon_disposition', 'The second half of a split measure must carry metcon="false".', **location)
                continue
            first_half = _uniform_durations(measure, findings_by_measure[measure], ignore_mrests=True)
            second_half = _uniform_durations(following, findings_by_measure[following], ignore_mrests=True)
            same_expected = (first_half is not None and second_half is not None
                             and first_half[1] == second_half[1])
            if not meter_change or same_expected:
                if not _complementary(first_half, second_half):
                    add('metcon_disposition', 'Same-meter split measures must have uniform layer durations that sum to one full bar.',
                        **location)
                    continue

        if stale or (xml_id and '#' + xml_id in encoding_notes):
            continue
        if durations is None:
            add('metcon_disposition', 'An unannotated partial measure requires uniform durations across all non-mRest-only layers.',
                **location)
            continue

        scope = _ancestor(measure, parents, {_SECTION, _MDIV})
        scope_measures = list(scope.iter(_MEASURE)) if scope is not None else []
        first = bool(scope_measures) and measure is scope_measures[0]
        last = bool(scope_measures) and measure is scope_measures[-1]
        previous, previous_meter_change = _adjacent_measure(measure, parents, following=False)
        actual, expected = durations
        if ((right == 'rptend' and ((last and actual < expected)
                                    or (not meter_change and _complementary(durations, uniform.get(following)))))
                or (previous is not None and previous.get('right') == 'rptend' and not previous_meter_change
                    and _complementary(uniform.get(previous), durations))
                or (right == 'end' and last and actual < expected)
                or (first and actual < expected)):
            continue
        add('metcon_disposition', 'An unannotated partial measure requires a repeat boundary, final barline, or opening anacrusis.',
            **location)
    return rows


def edition_rows(work, *, root_dir: Path, profile: dict, manifest: dict, mode: str) -> list[dict]:
    path = root_dir / work['file']
    rows = []
    severity = 'error' if mode == 'release' else 'warning'
    def add(check, message, element=None, *, actual='', hard=False):
        rows.append({'severity': 'error' if hard else severity, 'category': 'ddt_publication',
                     'origin': profile['id'], 'check': 'ddt.' + check,
                     'file': work['file'], 'xml_id': element.get(ID, '') if element is not None else '',
                     'element': element.tag.rsplit('}', 1)[-1] if element is not None else '',
                     'message': message, 'actual': actual})
    if not path.is_file():
        add('manifest_file', 'Selected manifest work does not exist.', hard=True)
        return rows
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        add('parse', str(exc), hard=True)
        return rows
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    work_review = work.get('review')
    if isinstance(work_review, dict):
        recorded_sha = work_review.get('input_sha256')
        if recorded_sha and recorded_sha != digest:
            add('review_hash',
                'Recorded review.input_sha256 disagrees with the current MEI file; re-verify and refresh review metadata.',
                actual=f'{recorded_sha[:12]} != {digest[:12]}', hard=True)
    ids = {element.get(ID): element for element in root.iter() if element.get(ID)}
    if root.get('meiversion') != profile['meiversion']:
        add('meiversion', 'Edition requires the configured MEI release/customization.', root,
            actual=root.get('meiversion', ''))
    declarations = []
    for raw in re.findall(r'<\?xml-model\s+(.*?)\?>', path.read_text(), flags=re.S):
        declarations.append(dict((name, value) for name, _, value in re.findall(r'([\w:.-]+)\s*=\s*([\'"])(.*?)\2', raw)))
    for syntax in ('http://relaxng.org/ns/structure/1.0', 'http://purl.oclc.org/dsdl/schematron'):
        if not any(d.get('href') == profile['schema_uri'] and d.get('schematypens') == syntax for d in declarations):
            add('schema_declaration', 'Missing exact configured xml-model declaration.', actual=syntax)
    for header_path in profile['required_header_paths']:
        element = find(root, header_path)
        if element is None or not (text(element) or list(element)):
            add('header_field', 'Required edition header field is absent/empty.', actual=header_path)
    availability = find(root, 'meiHead/fileDesc/pubStmt/availability')
    if availability is None or not any(node.get('target') == profile['digital_license_uri'] for node in availability.iter()):
        add('digital_license', 'The MEI-data license must occur in pubStmt/availability; source image rights do not satisfy it.')
    key = find(root, 'meiHead/altId[@type="repository-stem"]')
    if text(key) != work['key']:
        add('edition_key', 'Header local edition key disagrees with the work list.', key, actual=text(key))
    expected_name = work['key'] + ('.mei' if mode == 'release' else '_corr.mei')
    allowed_names = {expected_name} if mode == 'release' else {expected_name, work['key'] + '.mei'}
    if path.name not in allowed_names:
        add('filename', 'File identity does not meet the selected edition mode.', actual=path.name)
    uri = find(root, 'meiHead/fileDesc/pubStmt/identifier[@type="URI"]')
    if text(uri) != profile['public_base_url'] + work['file']:
        add('publication_uri', 'Canonical publication URI disagrees with the actual selected file.', uri, actual=text(uri))
    works = root.findall('m:meiHead/m:workList/m:work', NS)
    if len(works) != 1 or not works[0].get(ID):
        add('principal_work', 'Declare one principal work with a stable ID.')
    else:
        principal = works[0]
        catalogue = work.get('catalogue')
        if catalogue:
            catalogue_type = str(catalogue).split()[0]
            identifier = principal.find(f'm:identifier[@type="{catalogue_type}"]', NS)
            if text(identifier) != catalogue:
                add('catalogue', 'Catalogue identifier disagrees with the work list.', identifier, actual=text(identifier))
        for mdiv in root.findall('.//m:music//m:mdiv', NS):
            if '#' + principal.get(ID) not in mdiv.get('decls', '').split():
                add('work_link', 'mdiv must link to the principal work.', mdiv)
    for element in root.iter():
        if element.tag in {f'{{{MEI}}}change', f'{{{MEI}}}annot'}:
            pointers = element.get('resp', '').split()
            if element.tag.endswith('change') and not pointers:
                add('responsibility', 'Revision must name its responsible header declaration.', element)
            for pointer in pointers:
                target = ids.get(pointer.removeprefix('#'))
                if not pointer.startswith('#') or target is None or target.tag != f'{{{MEI}}}respStmt':
                    add('responsibility', 'Edition responsibility must point to a local respStmt.', element, actual=pointer)
    source_desc = find(root, 'meiHead/fileDesc/sourceDesc')
    sources = {} if source_desc is None else {s.get(ID):s for s in source_desc.iter(f'{{{MEI}}}source') if s.get(ID)}
    for source_id in work.get('consulted_sources', []):
        if source_id not in sources:
            add('source_identity', 'Consulted source lacks its addressable bibliography entry.', actual=source_id)
    base = sources.get(profile['base_source_id'])
    if base is not None:
        if profile['base_source_urn'] not in text(base):
            add('base_source_urn', 'Base-edition bibliography lacks the configured URN.', base)
        pages = base.findall('.//m:biblScope[@unit="page"]', NS)
        page_range = work.get('printed_page_range')
        if page_range and not any(all(p.get(k) == v for k,v in page_range.items()) for p in pages):
            add('printed_page_range', 'Printed page range disagrees with the selected work.', base)
    music = root.find('m:music', NS)
    if music is not None:
        for annotation in unverified_print_claims(root, work, digest):
            add('print_claim_evidence',
                'Printed pitch or height claim requires human responsibility, hash-bound review, or measured optical evidence.',
                annotation, actual=text(annotation),
                hard=mode == 'release' or profile.get('reject_unverified_print_claims_on_review') is True)
        missing = Counter(element.tag.rsplit('}',1)[-1] for element in music.iter()
                          if element.tag.rsplit('}',1)[-1] in profile['event_elements'] and not element.get(ID))
        if missing:
            add('event_ids', 'Addressable release events must have persistent IDs.', actual=str(dict(missing)))
        roles = work.get('staff_roles', {})
        staves = {e.get('n') for e in music.iter(f'{{{MEI}}}staff')}
        if set(roles) != staves or any(not role for role in roles.values()):
            add('staff_roles', 'Provide the actual per-work staff role mapping; the pilot mapping is not a corpus default.', actual=str(sorted(staves)))
        prefix = work.get('primary_canvas_prefix')
        surfaces = [e for e in music.iter(f'{{{MEI}}}surface') if prefix and e.get('corresp','').startswith(prefix)]
        if not surfaces:
            add('primary_facsimile', 'Selected work has no configured primary facsimile surfaces.')
        else:
            surface_ids = {e.get(ID) for e in surfaces}
            zone_surface = {z.get(ID):s.get(ID) for s in surfaces for z in s.iter(f'{{{MEI}}}zone') if z.get('type') == 'measure'}
            pagebreaks = [p for p in music.iter(f'{{{MEI}}}pb') if p.get('facs','').removeprefix('#') in surface_ids]
            if [p.get('facs','').removeprefix('#') for p in pagebreaks] != [s.get(ID) for s in surfaces]:
                add('page_sequence', 'Require one primary page break per surface, in source order.')
            for index, surface in enumerate(surfaces, 1):
                if surface.get('n') != str(index):
                    add('surface_number', 'Primary surfaces use a work-local sequence.', surface)
                if not surface.findall('m:graphic', NS):
                    add('primary_graphic', 'Primary surface needs an access graphic.', surface)
            active = None
            for element in music.iter():
                if element.tag == f'{{{MEI}}}pb':
                    if element.get('facs','').removeprefix('#') in surface_ids:
                        active = element.get('facs','').removeprefix('#')
                        expected = next(i for i,s in enumerate(surfaces,1) if s.get(ID) == active)
                        if element.get('n') != str(expected):
                            add('page_number', 'Primary page break number disagrees with its surface.', element)
                if element.tag == f'{{{MEI}}}measure':
                    facs = element.get('facs', '').split()
                    if len(facs) != 1 or facs[0].removeprefix('#') not in zone_surface:
                        add('measure_zone', 'Each measure needs exactly one primary measure-zone pointer.', element)
                    elif zone_surface[facs[0].removeprefix('#')] != active:
                        add('measure_page', 'Measure zone is not on the active primary surface.', element)
            # CAMAT runs its zone-topology checks only in its legacy publication profile.
            uses = Counter(p.removeprefix('#') for m in music.iter(f'{{{MEI}}}measure') for p in m.get('facs', '').split())
            for surface in surfaces:
                box = [surface.get(k) for k in ('ulx', 'uly', 'lrx', 'lry')]
                graphic = surface.find('m:graphic', NS)
                if None in box and graphic is not None:
                    box = ['0', '0', graphic.get('width'), graphic.get('height')]
                for zone in surface.iter(f'{{{MEI}}}zone'):
                    if zone.get('type') != 'measure':
                        continue
                    count = uses[zone.get(ID)]
                    if count == 0:
                        add('unused_measure_zone', 'Measure zone is not referenced by any measure.', zone)
                    elif count > 1:
                        add('shared_measure_zone', 'Measure zone is referenced by more than one measure.', zone, actual=str(count))
                    try:
                        ulx, uly, lrx, lry = (float(zone.get(k)) for k in ('ulx', 'uly', 'lrx', 'lry'))
                        left, top, right, bottom = (float(v) for v in box)
                    except (TypeError, ValueError):
                        continue  # CAMAT reports missing or non-numeric zone coordinates.
                    if ulx < left or uly < top or lrx > right or lry > bottom:
                        add('zone_bounds', 'Measure zone extends beyond its surface.', zone,
                            actual=f'{ulx:g},{uly:g},{lrx:g},{lry:g} outside {left:g},{top:g},{right:g},{bottom:g}')
        for annotation in music.iter(f'{{{MEI}}}annot'):
            if annotation.get('type') != 'editorial':
                continue
            label = annotation.get('label')
            if label not in profile['annotation_labels'] or not text(annotation) or not annotation.get('plist') or not annotation.get('resp'):
                add('annotation_fields', 'Editorial annotation needs category, text, affected-event pointers and responsibility.', annotation)
            if label == 'unresolved-reading':
                add('unresolved_reading', 'Reading remains explicitly unresolved.', annotation)
            if label == 'source-supported-emendation' and not annotation.get('source'):
                add('annotation_evidence', 'Source-supported emendation must identify its attesting witness.', annotation)
            if mode == 'release' and label in {'source-supported-emendation', 'conjectural-emendation'}:
                review = work.get('annotation_reviews', {}).get(annotation.get(ID))
                checks = profile['annotation_review_checks'] + (['witness_locator'] if label == 'source-supported-emendation' else [])
                if not reviewed(review, digest) or not all(review.get('checks', {}).get(check) is True for check in checks):
                    add('annotation_review', 'Source/encoded readings, rationale and evidence require hash-bound human review.', annotation)
    if mode == 'release':
        version = manifest.get('release_version')
        edition = find(root, 'meiHead/fileDesc/editionStmt/edition')
        if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+', version) or edition is None or edition.get('n') != version:
            add('release_version', 'Release edition version must agree with an explicit corpus release version.')
        published_date = find(root, 'meiHead/fileDesc/pubStmt/date')
        if not manifest.get('release_date') or published_date is None or published_date.get('isodate') != manifest['release_date']:
            add('release_date', 'Publication date must agree with the actual declared release date.')
        ref = manifest.get('immutable_git_ref')
        version_uri = find(root, 'meiHead/fileDesc/pubStmt/identifier[@type="versioned-URI"]')
        # A commit URL would have to contain its own commit; scripts/validate_corpus.py checks the tag's bytes.
        if not ref or not re.fullmatch(r'[0-9a-f]{40}', ref) or text(version_uri) != profile['public_base_url'].split('/blob/', 1)[0] + f'/blob/v{version}/' + work['file']:
            add('immutable_uri', 'Release needs a 40-hex immutable commit in the manifest and a versioned URI on the release tag.')
        if work.get('editorial_status') != 'finalized' or not reviewed(work.get('review'), digest) or not all((work.get('review') or {}).get('checks', {}).get(check) is True for check in profile['work_review_checks']):
            add('editorial_review', 'Finalized status needs editor/date sign-off bound to the current input hash.')
    return rows
