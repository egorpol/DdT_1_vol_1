#!/usr/bin/env python3
"""List musical suspects in the assembled works for triage against DdT.

Every row is a suspect, not an error: check it on the printed page before
changing anything, and never change notation only to silence a row.

Checks: duplicate pitches in a chord, unisons with a cross-staff note, notes
outside generous role ranges, isolated octave leaps, same-letter notes with
different accidentals struck together or overlapping (held vs. moving) in
different voices, bass-line and tutti-doubling pitch mismatches, figure
accidentals that no sounding note honours, figures over silence or with
doubtful text, tstamps past the barline, ties between different pitches, notes
without pitch, final barlines inside a movement (unless after a fermata or at a
movement boundary) or missing at a work's end, gestural accidentals that differ
from the regeneration rule (CAMAT on the written notation with every accid.ges
stripped), and optional event IDs present in a baseline tag but missing now.
Known idioms are left out: octave returns, figures over a held bass, grace-note
time advancement.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path

# CAMAT's resolver carries written accidentals to the barline and applies key signatures.
from camat.verovio_backend import _extract_mei_note_effective_alters

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from regenerate_accid_ges import check_work, format_expected, format_locations

MEI = '{http://www.music-encoding.org/ns/mei}'
ID = '{http://www.w3.org/XML/1998/namespace}id'
STEPS = {'c': 0, 'd': 2, 'e': 4, 'f': 5, 'g': 7, 'a': 9, 'b': 11}
LETTERS = 'cdefgab'
DURATIONS = {'long': Fraction(16), 'breve': Fraction(8), '1': Fraction(4), '2': Fraction(2), '4': Fraction(1),
             '8': Fraction(1, 2), '16': Fraction(1, 4), '32': Fraction(1, 8), '64': Fraction(1, 16)}
# Generous MIDI bounds per staff role; a note outside them is a likely octave slip.
RANGES = {
    # Woodwinds, brass & percussion (DdT 1 vol. 29/30 concertos)
    'flute': (60, 91), 'flute_1': (60, 91), 'flute_2': (60, 91),
    'oboe': (58, 88), 'oboe_1': (58, 88), 'oboe_2': (58, 88),
    'fagotto': (34, 72), 'bassoon': (34, 72),
    'horn_1': (43, 84), 'horn_2': (43, 84), 'corno_1': (43, 84), 'corno_2': (43, 84),
    'trumpet': (52, 91), 'trumpet_1': (52, 91), 'trumpet_2': (52, 91),
    'clarino_1': (52, 91), 'clarino_2': (52, 91),
    'timpani': (38, 57),
    # Strings
    'violin': (55, 88), 'violin_1': (55, 88), 'violin_2': (55, 88),
    'violin_concertato': (55, 93),
    'viola': (48, 81),
    'viola_da_gamba': (33, 79),
    'violoncello': (36, 76),
    'violoncello_e_basso': (31, 69),
    'bassi_e_fagotti': (31, 69),
    'basso': (31, 69), 'continuo': (31, 69),
    'violone': (28, 67), 'figured_continuo_bass': (31, 67),
    # Keyboards, organ (DdT 1 vol. 1 Tabulatura Nova) & continuo realizations
    'organ_upper': (43, 88), 'organ_lower': (33, 84), 'organ_pedal': (31, 67),
    'keyboard_upper': (43, 88), 'keyboard_lower': (33, 84),
    # Open-score vocal/canon voices (Part I No. 14 Canones aliquot, C1/C3/C4/F4 Partitur)
    'cantus': (55, 86), 'cantus_1': (55, 86), 'cantus_2': (55, 86),
    'altus': (48, 81), 'altus_1': (48, 81), 'altus_2': (48, 81),
    'tenor': (43, 76), 'tenor_1': (43, 76), 'tenor_2': (43, 76), 'tenor_3': (43, 76), 'tenor_4': (43, 76),
    'bassus': (33, 69),
    'cembalo_1_upper': (45, 88), 'cembalo_1_lower': (31, 72),
    'cembalo_2_upper': (45, 88), 'cembalo_2_lower': (31, 76),
    'cembalo_concertato_upper': (45, 88), 'cembalo_concertato_lower': (31, 76),
    'cembalo_upper': (45, 88), 'cembalo_lower': (31, 76),
    'keyboard_realization_upper': (45, 88), 'keyboard_realization_lower': (31, 72),
}
BASS_DOUBLING_ROLES = {
    'bassi_e_fagotti', 'violoncello_e_basso', 'basso', 'continuo',
    'violone', 'figured_continuo_bass',
    'cembalo_1_lower', 'cembalo_2_lower', 'keyboard_realization_lower',
}
TUTTI_DOUBLING_PAIRS = (
    ('oboe_1', 'violin_1'),
    ('oboe_2', 'violin_2'),
    ('flute', 'violin_1'),
    ('flute_1', 'violin_1'),
    ('flute_2', 'violin_2'),
    ('violin_concertato', 'violin_1'),
)
CONTROL = {'harm', 'dir', 'dynam', 'tempo', 'fermata', 'trill', 'mordent', 'turn', 'hairpin', 'slur', 'tie', 'arpeg'}
FIGURE_ACCIDENTALS = {'♯': 1, '#': 1, '♭': -1, 'b': -1, '♮': 0}
ALTER_NAMES = {-2: 'double flat', -1: 'flat', 0: 'natural', 1: 'sharp', 2: 'double sharp'}
# Semitones of the major or perfect interval per figure; ♯/♭ on a perfect one mean augmented/diminished.
MAJOR = {2: 2, 3: 4, 4: 5, 5: 7, 6: 9, 7: 11, 8: 12, 9: 14}
PERFECT = {4, 5, 8}


def local(tag):
    return tag.rsplit('}', 1)[-1]


def staff_sort_key(staff):
    text = str(staff or '')
    return (0, int(text), '') if text.isdigit() else (1, 0, text)


def duration(element):
    base = DURATIONS.get(element.get('dur', ''))
    if base is None:
        return None
    dots_raw = element.get('dots') or '0'
    dots = int(dots_raw) if dots_raw.isdigit() else 0
    return base * (2 - Fraction(1, 2 ** dots))


def key_alters(sig):
    match = re.fullmatch(r'(0)([sf]?)|([1-7])([sf])', sig or '')
    if not match:
        return None
    if match[1] is not None:
        return {}
    count, accidental = int(match[3]), match[4]
    letters = 'fcgdaeb' if accidental == 's' else 'beadgcf'
    return {letter: (1 if accidental == 's' else -1) for letter in letters[:count]}


def element_key_sig(element):
    """Extract a key signature from a <keySig> child or @keysig/@key.sig attribute."""
    signature = element.find(MEI + 'keySig')
    if signature is not None:
        parsed = key_alters(signature.get('sig'))
        if parsed is not None:
            return parsed
    for attr in ('keysig', 'key.sig'):
        parsed = key_alters(element.get(attr))
        if parsed is not None:
            return parsed
    return None


def has_opening_tempo(measure, by_id=None):
    """True when measure carries a movement-opening <tempo> at beat 1 (or opening @startid)."""
    for tempo in measure.findall(MEI + 'tempo'):
        tstamp = tempo.get('tstamp')
        if tstamp is None:
            startid = (tempo.get('startid') or '').removeprefix('#')
            if startid and by_id is not None and startid in by_id:
                if by_id[startid]['onset'] == 0:
                    return True
                continue
            return True
        try:
            if Fraction(tstamp) <= 1:
                return True
        except ValueError:
            pass
    return False


class Work:
    def __init__(self, entry, *, root_dir=None):
        self.key = entry['key']
        self.file = entry['file']
        self.roles = entry.get('staff_roles', {})
        base = ROOT if root_dir is None else Path(root_dir)
        path = Path(self.file)
        self.abs_path = path if path.is_absolute() else base / path
        self.root = ET.parse(self.abs_path).getroot()
        self.alters = _extract_mei_note_effective_alters(self.root)
        self.notes = []      # dicts: id, el, measure, staff, layer, onset, end, midi, pname, oct, alter, chord, grace
        self.measures = []   # (measure element, meter count, meter unit, key per staff, page)
        self.measure_containers = {}  # measure xml:id -> (mdiv id, section id)
        self.sequence = defaultdict(int)  # non-grace events so far per (staff, layer); rests count too
        self.unpitched = []  # (note, measure, staff) lacking @pname or @oct
        self.timeline()

    def timeline(self):
        music = self.root.find(MEI + 'music')
        parents = {child: parent for parent in music.iter() for child in parent}

        def enclosing(element, tag_name):
            cur = element
            while cur in parents:
                cur = parents[cur]
                if local(cur.tag) == tag_name:
                    return id(cur)
            return None

        all_staves = (
            set(self.roles)
            | {d.get('n') for d in music.iter(MEI + 'staffDef') if d.get('n')}
            | {s.get('n') for s in music.iter(MEI + 'staff') if s.get('n')}
        )
        count, unit, keys, page = 4, 4, {staff: {} for staff in all_staves}, ''
        for element in music.iter():
            tag = local(element.tag)
            if tag in {'scoreDef', 'staffDef'}:
                meter = element.find(MEI + 'meterSig')
                for source in (element, meter):
                    if source is None:
                        continue
                    mc = source.get('meter.count') or source.get('count')
                    mu = source.get('meter.unit') or source.get('unit')
                    if mc and mu and mc.isdigit() and mu.isdigit():
                        count, unit = int(mc), int(mu)
                sig = element_key_sig(element)
                if tag == 'scoreDef' and sig is not None:
                    for staff in all_staves | set(keys):
                        keys[staff] = dict(sig)
                elif tag == 'staffDef' and sig is not None and element.get('n'):
                    keys[element.get('n')] = dict(sig)
            elif tag == 'pb':
                page = element.get('n', '')
            elif tag == 'measure':
                self.measures.append((element, count, unit, {n: dict(k) for n, k in keys.items()}, page))
                self.measure_containers[id(element)] = (enclosing(element, 'mdiv'), enclosing(element, 'section'))
                length = Fraction(count * 4, unit)
                for staff in element.findall(MEI + 'staff'):
                    staff_n = staff.get('n') or ''
                    for layer_idx, layer in enumerate(staff.findall(MEI + 'layer'), start=1):
                        layer_n = layer.get('n') or f'?{layer_idx}'
                        self.walk(layer, Fraction(0), Fraction(1), element, staff_n, layer_n, length)

    def walk(self, parent, onset, scale, measure, staff, layer, length, in_grace=False):
        for child in parent:
            tag = local(child.tag)
            if tag in {'beam', 'bTrem'}:
                onset = self.walk(child, onset, scale, measure, staff, layer, length, in_grace)
            elif tag == 'fTrem':
                event_children = sum(1 for c in child if local(c.tag) in {'note', 'chord'})
                trem_scale = scale * Fraction(1, 2) if event_children == 2 else scale
                onset = self.walk(child, onset, trem_scale, measure, staff, layer, length, in_grace)
            elif tag == 'graceGrp':
                onset = self.walk(child, onset, scale, measure, staff, layer, length, True)
            elif tag == 'tuplet':
                try:
                    numbase, num = int(child.get('numbase') or ''), int(child.get('num') or '')
                    ratio = Fraction(numbase, num) if numbase > 0 and num > 0 else Fraction(1)
                except ValueError:
                    ratio = Fraction(1)
                onset = self.walk(child, onset, scale * ratio, measure, staff, layer, length, in_grace)
            elif tag in {'note', 'chord'}:
                notes = [child] if tag == 'note' else child.findall(MEI + 'note')
                is_grace = (
                    in_grace
                    or child.get('grace') is not None
                    or (tag == 'chord' and bool(notes) and all(n.get('grace') is not None for n in notes))
                )
                if not is_grace:
                    self.sequence[(staff, layer)] += 1
                span = (
                    Fraction(0)
                    if is_grace
                    else (duration(child) or max((duration(n) or 0 for n in notes), default=0)) * scale
                )
                for note in notes:
                    note_grace = is_grace or note.get('grace') is not None
                    eff_staff = note.get('staff') or child.get('staff') or staff
                    if note.get('pname') not in STEPS or not re.fullmatch(r'-?\d+', note.get('oct') or ''):
                        self.unpitched.append((note, measure, eff_staff))
                        continue
                    pname, octave = note.get('pname'), int(note.get('oct'))
                    alter = self.alters.get(id(note), 0)
                    self.notes.append({
                        'id': note.get(ID, ''), 'el': note, 'measure': measure,
                        'staff': eff_staff, 'layer': layer,
                        'onset': onset, 'end': onset + span, 'pname': pname, 'oct': octave, 'alter': alter,
                        'midi': 12 * (octave + 1) + STEPS[pname] + alter,
                        'chord': child if tag == 'chord' else None,
                        'seq': self.sequence[(staff, layer)],
                        'grace': note_grace,
                    })
                onset += span
            elif tag in {'rest', 'space', 'mRest', 'mSpace'}:
                self.sequence[(staff, layer)] += 1
                if tag in {'rest', 'space'}:
                    onset += (duration(child) or 0) * scale
                else:
                    onset += length
        return onset


def tstamp_onset(value, unit):
    return (Fraction(value) - 1) * Fraction(4, unit)


def spelled(note):
    return note['pname'].upper() + {-2: 'bb', -1: 'b', 0: '', 1: '#', 2: 'x'}.get(note['alter'], '?') + str(note['oct'])


def lint(work, *, page_mode=False):
    rows = []
    measure_info = {id(m): (m, count, unit, keys, page) for m, count, unit, keys, page in work.measures}

    def add(check, measure, staff, ids, detail):
        rows.append({'work': work.key, 'page': measure_info[id(measure)][4], 'measure': measure.get('n'),
                     'zone': measure.get('facs', '').removeprefix('#'), 'staff': staff, 'role': work.roles.get(staff, ''), 'check': check,
                     'xml_ids': ' '.join(ids), 'detail': detail})

    by_measure = defaultdict(list)
    for note in work.notes:
        by_measure[id(note['measure'])].append(note)
    by_id = {note['id']: note for note in work.notes if note['id']}

    chords = defaultdict(list)
    for note in work.notes:
        if note['chord'] is not None:
            chords[id(note['chord'])].append(note)
    for members in chords.values():
        seen = Counter((n['pname'], n['oct']) for n in members)
        for (pname, octave), number in seen.items():
            if number > 1:
                same = [n for n in members if (n['pname'], n['oct']) == (pname, octave)]
                add('chord_duplicate_pitch', same[0]['measure'], same[0]['staff'], [n['id'] for n in same],
                    f'{number}× {spelled(same[0])} in one chord ({" ".join(spelled(n) for n in members)})')

    for key, notes in by_measure.items():
        measure, count, unit, keys, _ = measure_info[key]
        real_notes = sorted((n for n in notes if not n['grace']),
                            key=lambda n: (n['onset'], staff_sort_key(n['staff']), n['layer']))
        clashes = defaultdict(dict)
        held_clashes = defaultdict(lambda: ({}, {}))
        for i, a in enumerate(real_notes):
            for b in real_notes[i + 1:]:
                if b['onset'] > a['onset'] and b['onset'] >= a['end']:
                    break
                cross = any(n['el'].get('staff') or (n['chord'] is not None and n['chord'].get('staff')) for n in (a, b))
                if a['staff'] == b['staff'] and a['onset'] == b['onset'] and a['midi'] == b['midi'] and cross:
                    add('same_staff_unison', measure, a['staff'], [a['id'], b['id']],
                        f'{spelled(a)} twice on staff {a["staff"]} at beat {float(a["onset"] * unit / 4 + 1):g} '
                        f'(layers {a["layer"]}/{b["layer"]})')
                if a['pname'] == b['pname'] and a['alter'] != b['alter'] \
                        and (a['staff'], a['layer']) != (b['staff'], b['layer']):
                    if a['onset'] == b['onset']:
                        clashes[(a['onset'], a['pname'])].update({id(a): a, id(b): b})
                    else:
                        held_clashes[(b['onset'], a['pname'])][0][id(a)] = a
                        held_clashes[(b['onset'], a['pname'])][1][id(b)] = b
        for (onset, pname), group in clashes.items():
            members = sorted(group.values(), key=lambda n: (staff_sort_key(n['staff']), n['layer']))
            staves = '+'.join(sorted({n['staff'] for n in members}, key=staff_sort_key))
            add('accidental_clash', measure, staves, [n['id'] for n in members],
                f'struck together at beat {float(onset * unit / 4 + 1):g}: '
                + ', '.join(f'{spelled(n)} (staff {n["staff"]})' for n in members))
        for (onset, pname), (held_map, struck_map) in sorted(held_clashes.items()):
            if (onset, pname) in clashes:
                continue
            held_list = sorted(held_map.values(), key=lambda n: (staff_sort_key(n['staff']), n['layer']))
            struck_list = sorted(struck_map.values(), key=lambda n: (staff_sort_key(n['staff']), n['layer']))
            members = held_list + struck_list
            staves = '+'.join(sorted({n['staff'] for n in members}, key=staff_sort_key))
            add('accidental_clash_held', measure, staves, [n['id'] for n in members],
                f'held vs struck at beat {float(onset * unit / 4 + 1):g}: '
                'held ' + ', '.join(f'{spelled(n)} (staff {n["staff"]})' for n in held_list)
                + '; struck ' + ', '.join(f'{spelled(n)} (staff {n["staff"]})' for n in struck_list))

    # Bass-line doubling check across continuo / ripieno bass staves.
    bass_staves = sorted((s for s, r in work.roles.items() if r in BASS_DOUBLING_ROLES), key=staff_sort_key)
    if len(bass_staves) >= 2:
        bass_by_measure = {}
        pair_stats = defaultdict(lambda: [0, 0])  # (s1, s2) -> [shared, same_pc]
        for measure, count, unit, _, _ in work.measures:
            by_st_on = defaultdict(list)
            for n in by_measure[id(measure)]:
                if not n['grace'] and n['staff'] in bass_staves:
                    by_st_on[(n['staff'], n['onset'])].append(n)
            lowest_by_on = defaultdict(dict)
            for (st, on), group in by_st_on.items():
                lowest_by_on[on][st] = min(group, key=lambda n: n['midi'])
            bass_by_measure[id(measure)] = lowest_by_on
            for lowest in lowest_by_on.values():
                active = sorted(lowest, key=staff_sort_key)
                for idx, s1 in enumerate(active):
                    for s2 in active[idx + 1:]:
                        pair_stats[(s1, s2)][0] += 1
                        if lowest[s1]['midi'] % 12 == lowest[s2]['midi'] % 12:
                            pair_stats[(s1, s2)][1] += 1
        qualifying_pairs = {
            pair for pair, (shared, same_pc) in pair_stats.items()
            if shared < 20 or same_pc / shared >= 0.50
        }
        for measure, count, unit, _, _ in work.measures:
            for onset, lowest in sorted(bass_by_measure[id(measure)].items()):
                active = sorted(lowest, key=staff_sort_key)
                if len(active) < 2:
                    continue
                involved = set()
                for idx, s1 in enumerate(active):
                    for s2 in active[idx + 1:]:
                        if (s1, s2) in qualifying_pairs and lowest[s1]['midi'] != lowest[s2]['midi']:
                            involved.update((s1, s2))
                if not involved:
                    continue
                # Include any other active bass staff that doubles with an involved staff for full context.
                context = sorted(
                    {s for s in active if s in involved or any((min(s, o, key=staff_sort_key), max(s, o, key=staff_sort_key)) in qualifying_pairs for o in involved)},
                    key=staff_sort_key,
                )
                members = [lowest[s] for s in context]
                add('bass_doubling_mismatch', measure, '+'.join(context), [n['id'] for n in members],
                    f'beat {float(onset * unit / 4 + 1):g}: '
                    + ', '.join(f'{spelled(n)} (staff {n["staff"]})' for n in members))

    # Tutti-doubling check for expected unison/doubling pairs in same-rhythm bars.
    role_to_staves = defaultdict(list)
    for st, role in work.roles.items():
        role_to_staves[role].append(st)
    for r1, r2 in TUTTI_DOUBLING_PAIRS:
        for s1 in sorted(role_to_staves.get(r1, ()), key=staff_sort_key):
            for s2 in sorted(role_to_staves.get(r2, ()), key=staff_sort_key):
                if s1 == s2:
                    continue
                for measure, count, unit, _, _ in work.measures:
                    b1, b2 = defaultdict(list), defaultdict(list)
                    for n in by_measure[id(measure)]:
                        if n['grace']:
                            continue
                        if n['staff'] == s1:
                            b1[n['onset']].append(n)
                        elif n['staff'] == s2:
                            b2[n['onset']].append(n)
                    if not b1 or set(b1) != set(b2) or len(b1) < 3:
                        continue
                    matches = 0
                    diffs = []
                    for onset in sorted(b1):
                        p1 = {n['midi'] for n in b1[onset]}
                        p2 = {n['midi'] for n in b2[onset]}
                        if p1 & p2:
                            matches += 1
                        else:
                            diffs.append((onset, b1[onset], b2[onset]))
                    if diffs and Fraction(matches, len(b1)) >= Fraction(2, 3):
                        staves = '+'.join(sorted((s1, s2), key=staff_sort_key))
                        for onset, n1s, n2s in diffs:
                            ids = [n['id'] for n in n1s + n2s if n['id']]
                            add('tutti_doubling_mismatch', measure, staves, ids,
                                f'beat {float(onset * unit / 4 + 1):g} ({matches}/{len(b1)} bar match): '
                                + '/'.join(spelled(n) for n in n1s) + f' (staff {s1}, {r1}) vs '
                                + '/'.join(spelled(n) for n in n2s) + f' (staff {s2}, {r2})')

    # @accid.ges must match scripts/regenerate_accid_ges.py exactly (one shared rule).
    # Notes CAMAT leaves unresolved are not reported here; missing_pitch covers notes without pitch.
    # Staff comes from the lint's own note record, which honours a cross-staff chord's @staff.
    measure_of = {n.get(ID): m for m, *_ in work.measures for n in m.iter(MEI + 'note')}
    diffs, _ = check_work({'key': work.key, 'file': str(work.abs_path)})
    for decision in diffs:
        note = by_id.get(decision['id'])
        if note is not None:
            measure, staff, pitch = note['measure'], note['staff'], spelled(note)
        else:
            measure, staff, pitch = measure_of[decision['id']], decision['staff'], decision['id']
        current, target = format_locations(decision['locations']), format_expected(decision['keep'], decision['add'])
        if decision['alter_full'] != decision['alter_bare']:
            detail = (f'{pitch} sounds {ALTER_NAMES.get(decision["alter_full"], "?")}; '
                      f'the written notation gives {ALTER_NAMES.get(decision["alter_bare"], "?")}: '
                      f'current={current} target={target}')
        else:
            detail = f'{pitch}: current={current} target={target}'
        add('accid_ges_mismatch', measure, staff, [decision['id']], detail)

    for staff, role in work.roles.items():
        low, high = RANGES.get(role, (0, 127))
        for note in work.notes:
            if note['staff'] == staff and not low <= note['midi'] <= high:
                add('out_of_range', note['measure'], staff, [note['id']],
                    f'{spelled(note)} (MIDI {note["midi"]}) outside {role} bounds {low}–{high}')

    lines = defaultdict(list)
    for note in work.notes:
        if not note['grace'] and note['chord'] is None and note['el'].get('staff') is None:
            lines[(note['staff'], note['layer'])].append(note)
    for (staff, layer), line in lines.items():
        order = sorted(line, key=lambda n: n['seq'])
        for a, b, c in zip(order, order[1:], order[2:]):
            if (b['seq'] - a['seq'], c['seq'] - b['seq']) != (1, 1):
                continue  # a rest or a chord separates the notes
            up, down = b['midi'] - a['midi'], c['midi'] - b['midi']
            octave_return = abs(up) == abs(down) == 12 and a['midi'] == c['midi']
            if abs(up) >= 10 and abs(down) >= 10 and up * down < 0 and abs(c['midi'] - a['midi']) <= 2 and not octave_return:
                add('octave_displacement', b['measure'], staff, [b['id']],
                    f'{spelled(a)} → {spelled(b)} → {spelled(c)}: isolated leap of {up:+d}/{down:+d} semitones')

    for measure, count, unit, keys, _ in work.measures:
        notes = [n for n in by_measure[id(measure)] if not n['grace']]
        for event in measure:
            tag = local(event.tag)
            if tag not in CONTROL or not event.get('tstamp'):
                continue
            try:
                stamp = Fraction(event.get('tstamp'))
            except ValueError:
                continue
            if stamp >= count + 1 or stamp < 0:
                add('tstamp_beyond_bar', measure, event.get('staff', ''), [event.get(ID, '')],
                    f'{tag} at tstamp {event.get("tstamp")} in a {count}/{unit} bar')
        for harm in measure.findall(MEI + 'harm'):
            staff = harm.get('staff')
            try:
                onset = tstamp_onset(harm.get('tstamp') or '1', unit)
            except ValueError:
                continue
            bass = [n for n in notes if n['staff'] == staff and n['onset'] <= onset < n['end']]
            figures = [''.join(f.itertext()).strip() for f in harm.iter(MEI + 'f')]
            if not bass:  # figures over a held bass note are normal
                add('figure_over_silence', measure, staff, [harm.get(ID, '')],
                    f'figures {figures} at tstamp {harm.get("tstamp")}: no note sounds there on staff {staff}')
            for figure in figures:
                if not figure or '?' in figure or re.search(r'[^0-9♯♭♮#b() +\-/]', figure):
                    add('figure_text', measure, staff, [harm.get(ID, '')], f'figure text {figure!r}')
            if not bass:
                continue
            low = min(bass, key=lambda n: n['midi'])
            for figure in figures:
                for number, accidental in re.findall(r'(\d*)\s*([♯#♭b♮])', figure.replace('(', '').replace(')', '')):
                    interval = int(number or 3)
                    letter = LETTERS[(LETTERS.index(low['pname']) + interval - 1) % 7]
                    base = keys.get(staff, {}).get(letter, 0)
                    expected = 0 if accidental == '♮' else base + FIGURE_ACCIDENTALS[accidental]
                    # Old figures may instead name the interval's quality (5♭ over B♮ = F♮, a diminished fifth).
                    size = MAJOR.get(interval if interval < 10 else interval - 7)
                    quality = None if size is None or accidental == '♮' else \
                        size + (FIGURE_ACCIDENTALS[accidental] if size in {MAJOR[k] for k in PERFECT} else min(FIGURE_ACCIDENTALS[accidental], 0))
                    sounding = [n for n in notes if n['pname'] == letter and n['onset'] <= onset < n['end']
                                and n['staff'] != staff]
                    wrong = [n for n in sounding if n['alter'] != expected
                             and (quality is None or (n['midi'] - low['midi']) % 12 != quality % 12)]
                    if wrong:
                        add('figure_accidental_conflict', measure, staff, [harm.get(ID, '')] + [n['id'] for n in wrong],
                            f'figure {figure!r} over {spelled(low)} asks {letter.upper()}'
                            f'{ {-2: "bb", -1: "b", 0: "", 1: "#", 2: "x"}.get(expected, "?") }; sounding: '
                            + ', '.join(f'{spelled(n)} (staff {n["staff"]})' for n in wrong))

    # A final barline closes a work or a movement (new mdiv/section, meter/key change,
    # opening <tempo> on the next measure, or a fermata).
    for index, (measure, count, unit, keys, _) in enumerate(work.measures):
        right, last = measure.get('right') or '', index == len(work.measures) - 1
        held = measure.find(f'.//{MEI}fermata') is not None or any(e.get('fermata') for e in measure.iter())
        closes_movement = False
        if not last:
            next_m, next_count, next_unit, next_keys, _ = work.measures[index + 1]
            closes_movement = (
                work.measure_containers.get(id(measure)) != work.measure_containers.get(id(next_m))
                or (count, unit) != (next_count, next_unit)
                or keys != next_keys
                or has_opening_tempo(next_m, by_id)
            )
        if right == 'end' and not last and not held and not closes_movement:
            add('final_barline_inside_work', measure, '', [measure.get(ID, '')],
                'final barline (right="end") before the last measure, with no fermata or movement boundary')
        if last and not page_mode and right != 'end' and not right.startswith('rpt'):
            add('work_end_barline', measure, '', [measure.get(ID, '')],
                f'the last measure ends with right={right or "single"!r}, not a final or repeat barline')

    def _clef_pair(clef, by_clef_id):
        if clef.get('shape') and clef.get('line'):
            return str(clef.get('shape')), str(clef.get('line'))
        target = by_clef_id.get((clef.get('sameas') or '').removeprefix('#'))
        if target is not None and target.get('shape') and target.get('line'):
            return str(target.get('shape')), str(target.get('line'))
        return None

    def _tuplet_scale(element, scale):
        try:
            numbase, num = int(element.get('numbase') or '2'), int(element.get('num') or '3')
            ratio = Fraction(numbase, num) if numbase > 0 and num > 0 else Fraction(1)
        except (TypeError, ValueError, ZeroDivisionError):
            ratio = Fraction(1)
        return scale * ratio

    def _event_duration(element, scale):
        tag = local(element.tag)
        notes = [element] if tag == 'note' else element.findall(MEI + 'note') if tag == 'chord' else []
        is_grace = element.get('grace') is not None or (
            tag == 'chord' and bool(notes) and all(n.get('grace') is not None for n in notes)
        )
        if is_grace:
            return Fraction(0)
        dur = element.get('dur') or ('1' if tag in {'mRest', 'mSpace'} else '4')
        if tag == 'chord' and not element.get('dur'):
            member = element.find(MEI + 'note')
            dur = (member.get('dur') if member is not None else None) or '4'
        dots = int(element.get('dots') or 0) if str(element.get('dots') or '0').isdigit() else 0
        return DURATIONS.get(dur, Fraction(0)) * (2 - Fraction(1, 2 ** dots)) * scale

    def _layer_clef_onsets(layer):
        onset = Fraction(0)
        found = []

        def _container_scale(element, scale, tag):
            if tag == 'tuplet':
                return _tuplet_scale(element, scale)
            if tag == 'fTrem':
                event_children = sum(1 for c in element if local(c.tag) in {'note', 'chord'})
                return scale * Fraction(1, 2) if event_children == 2 else scale
            return scale

        def walk(container, start, scale, in_grace=False):
            pos = start
            items = []
            for nested in container:
                ntag = local(nested.tag)
                if ntag == 'clef':
                    items.append((pos, nested))
                elif ntag == 'graceGrp':
                    items.extend(walk(nested, pos, scale, True))
                elif ntag in {'beam', 'tuplet', 'bTrem', 'fTrem'}:
                    nscale = _container_scale(nested, scale, ntag)
                    items.extend(walk(nested, pos, nscale, in_grace))
                    pos += dur_of(nested, scale, in_grace)
                elif ntag in {'note', 'chord', 'rest', 'space', 'mRest', 'mSpace'}:
                    if not in_grace:
                        pos += _event_duration(nested, scale)
            return items

        def dur_of(container, scale, in_grace=False):
            if local(container.tag) == 'graceGrp' or in_grace:
                return Fraction(0)
            total = Fraction(0)
            for nested in container:
                ntag = local(nested.tag)
                if ntag == 'graceGrp':
                    continue
                if ntag in {'beam', 'tuplet', 'bTrem', 'fTrem'}:
                    nscale = _container_scale(nested, scale, ntag)
                    total += dur_of(nested, nscale, in_grace)
                elif ntag in {'note', 'chord', 'rest', 'space', 'mRest', 'mSpace'}:
                    total += _event_duration(nested, scale)
            return total

        for child in layer:
            tag = local(child.tag)
            if tag == 'clef':
                found.append((onset, child))
            elif tag == 'graceGrp':
                found.extend(walk(child, onset, Fraction(1), True))
            elif tag in {'beam', 'tuplet', 'bTrem', 'fTrem'}:
                nscale = _container_scale(child, Fraction(1), tag)
                found.extend(walk(child, onset, nscale))
                onset += dur_of(child, Fraction(1))
            elif tag in {'note', 'chord', 'rest', 'space', 'mRest', 'mSpace'}:
                onset += _event_duration(child, Fraction(1))
        return found

    by_clef_id = {el.get(ID): el for el in work.root.iter(MEI + 'clef') if el.get(ID)}
    for measure, _count, _unit, _keys, _page in work.measures:
        for staff in measure.findall(MEI + 'staff'):
            layers = staff.findall(MEI + 'layer')
            if len(layers) < 2:
                continue
            primary = []
            doc_clefs = []
            for layer_idx, layer in enumerate(layers):
                for onset, clef in _layer_clef_onsets(layer):
                    doc_clefs.append(clef)
                    if clef.get('shape') and clef.get('line'):
                        primary.append((onset, layer_idx, clef))
            if not primary:
                continue
            primary.sort(key=lambda item: (item[0], item[1]))
            latest = primary[-1][2]
            latest_pair = (str(latest.get('shape')), str(latest.get('line')))
            last_clef = doc_clefs[-1] if doc_clefs else None
            last_pair = _clef_pair(last_clef, by_clef_id) if last_clef is not None else None
            if last_pair is not None and last_pair != latest_pair:
                add('exit_clef_conflict', measure, staff.get('n') or '',
                    [latest.get(ID, ''), last_clef.get(ID, '')],
                    f'last staff clef resolves to {last_pair[0]}{last_pair[1]} but temporally latest primary clef is {latest_pair[0]}{latest_pair[1]}')

    for note, measure, staff in work.unpitched:
        add('missing_pitch', measure, staff, [note.get(ID, '')],
            f'note with pname={note.get("pname")!r} oct={note.get("oct")!r}')

    for tie in work.root.iter(MEI + 'tie'):
        start, end = (by_id.get(tie.get(k, '').removeprefix('#')) for k in ('startid', 'endid'))
        if start and end and start['midi'] != end['midi']:
            add('tie_pitch_mismatch', start['measure'], start['staff'], [tie.get(ID, ''), start['id'], end['id']],
                f'tie joins {spelled(start)} to {spelled(end)}')
    return rows


def lint_mei_path(path, *, key=None, staff_roles=None, page_mode=False):
    """Run musical_lint directly on an MEI file path (work-level or standalone page)."""
    mei_path = Path(path).resolve()
    entry = {
        'key': key or mei_path.stem,
        'file': str(mei_path),
        'staff_roles': staff_roles if staff_roles is not None else {'1': 'organ_upper', '2': 'organ_lower'},
    }
    work = Work(entry, root_dir=mei_path.parent)
    return lint(work, page_mode=page_mode)


def id_churn(work, tag, events):
    if not tag:
        return []
    try:
        old = subprocess.run(['git', '-C', str(ROOT), 'show', f'{tag}:{work.file}'], capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        return []
    old_root = ET.fromstring(old)
    now = {e.get(ID) for e in work.root.iter() if e.get(ID)}
    rows = []
    for element in old_root.find(MEI + 'music').iter():
        if local(element.tag) in events and element.get(ID) and element.get(ID) not in now:
            rows.append({'work': work.key, 'page': '', 'measure': '', 'zone': '', 'staff': element.get('staff', ''), 'role': '',
                         'check': 'event_id_removed', 'xml_ids': element.get(ID),
                         'detail': f'{local(element.tag)} present in {tag}, missing now'})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--manifest', default='validation/editorial-works.json')
    parser.add_argument('--baseline-tag', default=None,
                        help='optional git tag/ref to check for removed event xml:ids')
    parser.add_argument('--work', action='append', help='limit to work keys')
    parser.add_argument('--out', default='validation/runs/musical-lint/suspects.csv',
                        help='CSV path (relative paths resolve against the repository root)')
    args = parser.parse_args(argv)
    events = set(json.loads((ROOT / 'validation/profile.json').read_text(encoding='utf-8'))['event_elements'])
    entries = json.loads((ROOT / args.manifest).read_text(encoding='utf-8'))['works']
    if args.work:
        wanted = set(args.work)
        missing = wanted - {e['key'] for e in entries}
        if missing:
            raise SystemExit(f'unknown work key(s): {", ".join(sorted(missing))}')
        entries = [e for e in entries if e['key'] in wanted]
    rows = []
    for entry in entries:
        work = Work(entry)
        rows += lint(work) + id_churn(work, args.baseline_tag, events)
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=['work', 'page', 'measure', 'zone', 'staff', 'role', 'check', 'xml_ids', 'detail'])
        writer.writeheader()
        writer.writerows(rows)
    for (check,), number in sorted(Counter((r['check'],) for r in rows).items()):
        print(f'{number:6d}  {check}')
    try:
        shown = out.relative_to(ROOT)
    except ValueError:
        shown = out
    print(f'{len(rows)} suspects -> {shown}')


if __name__ == '__main__':
    sys.exit(main())
