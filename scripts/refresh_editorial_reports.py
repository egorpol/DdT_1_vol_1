#!/usr/bin/env python3
"""Refresh tracked, per-score editorial CSVs with current CAMAT and DdT checks."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import platform
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from validate_corpus import _scope_count_mismatches, corpus_exit_code, plan_corpus_validation

CACHE_VERSION = 1
CAMAT_KEYS = (
    'module_version', 'distribution_version', 'git_branch', 'git_commit',
    'source_tree_sha256', 'working_tree_dirty',
)
DEPENDENCY_PACKAGES = ('lxml', 'Pillow', 'saxonche', 'verovio', 'music21', 'partitura')
COLUMNS = ['severity', 'category', 'origin', 'check', 'file', 'line', 'element',
           'xml_id', 'measure_n', 'staff_n', 'layer_n', 'message', 'expected', 'actual', 'context']


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _canonical_json(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def _sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _xmllint_version():
    path = shutil.which('xmllint')
    if not path:
        return ''
    try:
        proc = subprocess.run([path, '--version'], capture_output=True, text=True)
        text = (proc.stderr or proc.stdout or '').strip().splitlines()
        return text[0] if text else ''
    except OSError:
        return ''


def current_toolchain_identity(*, root=ROOT, xmllint_version=None):
    """Return CAMAT provenance, dependency versions, and interpreter/xmllint identity."""
    del root  # Corpus-repo git identity must never leak into CAMAT provenance.
    camat = {key: None for key in CAMAT_KEYS}
    camat['working_tree_dirty'] = False
    try:
        from camat.mei_validation import camat_provenance
        raw = camat_provenance() or {}
        for key in ('module_version', 'distribution_version', 'git_branch', 'git_commit', 'source_tree_sha256'):
            if key in raw:
                camat[key] = raw.get(key)
        if 'working_tree_dirty' in raw:
            camat['working_tree_dirty'] = bool(raw.get('working_tree_dirty'))
        elif raw.get('git_status') is not None:
            camat['working_tree_dirty'] = bool(raw.get('git_status'))
    except Exception:
        pass
    dependency_versions = {}
    for name in DEPENDENCY_PACKAGES:
        try:
            dependency_versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            dependency_versions[name] = None
    return {
        'camat': camat,
        'dependency_versions': dependency_versions,
        'python_version': platform.python_version(),
        'xmllint_version': _xmllint_version() if xmllint_version is None else xmllint_version,
    }


def _effective_options(check_network):
    return {
        'mode': 'review',
        'check_network': bool(check_network),
        'check_verovio': True,
        'check_camat_parse': True,
        'check_editorial_diagnostics': True,
        'check_group_diagnostics': True,
        'check_ppq': True,
        'check_schematron': True,
        'parsing_backend': 'verovio',
    }


def compute_global_fingerprint(plan, identity, *, root, check_network):
    root = Path(root)
    schema = plan.get('schema')
    profile_path = plan.get('profile_path')
    schema_info = {
        'file': Path(schema).relative_to(root).as_posix() if schema and Path(schema).is_file() and Path(schema).is_relative_to(root) else (str(schema) if schema else ''),
        'sha256': digest(schema) if schema and Path(schema).is_file() else '',
    }
    code_hashes = {}
    for rel in ('validation/rules.py', 'scripts/validate_corpus.py', 'scripts/refresh_editorial_reports.py'):
        path = root / rel
        code_hashes[rel] = digest(path) if path.is_file() else ''
    manifest = plan.get('manifest') if isinstance(plan.get('manifest'), dict) else {}
    manifest_global = {key: value for key, value in manifest.items() if key not in {'works', 'scope'}}
    payload = {
        'cache_version': CACHE_VERSION,
        'camat': identity['camat'],
        'dependency_versions': identity['dependency_versions'],
        'python_version': identity['python_version'],
        'xmllint_version': identity['xmllint_version'],
        'schema': schema_info,
        'profile_sha256': digest(profile_path) if profile_path and Path(profile_path).is_file() else '',
        'code_hashes': code_hashes,
        'manifest_global': manifest_global,
        'scope_count_mismatches': _scope_count_mismatches(manifest) if manifest else [],
        'options': _effective_options(check_network),
    }
    return _sha256_text(_canonical_json(payload)), payload


def _local_graphic_fingerprint_rows(mei_path):
    """Hash local (non-HTTP) MEI <graphic target> files resolved next to the score."""
    mei_path = Path(mei_path)
    rows = []
    try:
        root = ET.parse(mei_path).getroot()
    except (OSError, ET.ParseError):
        return rows
    for el in root.iter():
        tag = el.tag.rsplit('}', 1)[-1] if isinstance(el.tag, str) else ''
        if tag != 'graphic':
            continue
        target = el.get('target') or ''
        if not target or target.startswith('http://') or target.startswith('https://'):
            continue
        path = (mei_path.parent / target)
        exists = path.is_file()
        rows.append({
            'target': target,
            'exists': exists,
            'sha256': digest(path) if exists else None,
        })
    rows.sort(key=lambda item: item['target'])
    return rows


def compute_work_fingerprint(work, *, toolchain_fingerprint, input_sha256, report_file, root=ROOT):
    mei_path = Path(root) / work['file']
    payload = {
        'toolchain_fingerprint': toolchain_fingerprint,
        'work': work,
        'input_sha256': input_sha256,
        'report_file': report_file,
        'local_graphics': _local_graphic_fingerprint_rows(mei_path) if mei_path.is_file() else [],
    }
    return _sha256_text(_canonical_json(payload))


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _work_review_dates(work):
    dates = []
    review = work.get('review')
    if isinstance(review, dict):
        parsed = _parse_iso_date(review.get('date'))
        if parsed is not None:
            dates.append(parsed)
    annotation_reviews = work.get('annotation_reviews')
    if isinstance(annotation_reviews, dict):
        for item in annotation_reviews.values():
            if isinstance(item, dict):
                parsed = _parse_iso_date(item.get('date'))
                if parsed is not None:
                    dates.append(parsed)
    return dates


def _date_forces_revalidate(work, prev_completed_date):
    today = date.today()
    for item in _work_review_dates(work):
        if item > today:
            return True
        if prev_completed_date is not None and item > prev_completed_date:
            return True
    return False


def _cached_entry_failed(entry):
    return (
        entry.get('mei_conformance') != 'passed'
        or entry.get('consumer_diagnostics') != 'passed'
        or entry.get('ddt_publication_acceptance') in {'failed', 'incomplete'}
        or entry.get('completion_status') != 'completed'
    )


def _previous_summary(root):
    path = Path(root) / 'validation' / 'editorial-reports.json'
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _cache_header_matches(previous, identity, fingerprint_payload, global_fp):
    if not isinstance(previous, dict):
        return False
    if previous.get('cache_version') != CACHE_VERSION:
        return False
    if previous.get('toolchain_fingerprint') != global_fp:
        return False
    if previous.get('camat') != identity['camat']:
        return False
    if previous.get('dependency_versions') != identity['dependency_versions']:
        return False
    if previous.get('schema') != fingerprint_payload['schema']:
        return False
    prev_options = previous.get('options')
    expected = fingerprint_payload['options']
    if prev_options == expected:
        return True
    if not isinstance(prev_options, dict):
        return False
    # Worker records store a slightly different options dict; require the overlapping flags.
    aliases = {
        'check_editorial_diagnostics': 'editorial_diagnostics',
        'check_group_diagnostics': 'group_diagnostics',
    }
    for key, value in expected.items():
        if key == 'mode':
            continue
        recorded = prev_options.get(key)
        if recorded is None and key in aliases:
            recorded = prev_options.get(aliases[key])
        if recorded is None:
            return False
        if recorded != value and bool(recorded) != bool(value):
            return False
    return True


def _work_cache_eligible(previous_entry, *, work, work_fp, input_sha256, dest_rel, destination, work_obj, prev_completed_date):
    if not isinstance(previous_entry, dict):
        return False
    if previous_entry.get('work_fingerprint') != work_fp:
        return False
    if previous_entry.get('input_file') != work['file']:
        return False
    if previous_entry.get('input_sha256') != input_sha256:
        return False
    if previous_entry.get('report_file') != dest_rel:
        return False
    if previous_entry.get('completion_status') != 'completed':
        return False
    if previous_entry.get('input_unchanged') is not True:
        return False
    checks = previous_entry.get('checks')
    if not isinstance(checks, dict):
        return False
    if any(isinstance(item, dict) and item.get('status') == 'execution-error' for item in checks.values()):
        return False
    if previous_entry.get('native_crash_recovery'):
        return False
    if not Path(destination).is_file():
        return False
    if digest(destination) != previous_entry.get('report_sha256'):
        return False
    if _date_forces_revalidate(work_obj, prev_completed_date):
        return False
    return True


def report_path(root, work):
    source = Path(root) / work['file']
    return source.with_name(source.stem + '_consistency_report.csv')


def editorial_rows(result, work, root):
    """Keep validator findings intact, with portable paths and source locations."""
    from lxml import etree
    root = Path(root).resolve()
    source = root / work['file']
    ids = {}
    try:
        tree = etree.parse(str(source), etree.XMLParser(collect_ids=False))
        for element in tree.iter():
            value = element.get('{http://www.w3.org/XML/1998/namespace}id')
            if value:
                ids.setdefault(value, element)
    except (OSError, etree.XMLSyntaxError):
        pass  # Parse failures are already findings; retain their report.
    rows = []
    for finding in result.findings:
        row = {name: finding.get(name, '') for name in COLUMNS}
        row['file'] = row['file'] or work['file']  # One score per validation run.
        row['origin'] = row['origin'] or 'CAMAT'
        for name, value in row.items():
            if isinstance(value, str):
                row[name] = value.replace(str(root) + '/', '').replace(str(root), '.')
            elif value is None:
                row[name] = ''
        element = ids.get(row['xml_id'])
        if element is not None:
            if not row['line']:
                row['line'] = element.sourceline or ''
            if not row['element']:
                row['element'] = etree.QName(element).localname
            for ancestor in [element, *element.iterancestors()]:
                name = etree.QName(ancestor).localname
                column = {'measure': 'measure_n', 'staff': 'staff_n', 'layer': 'layer_n'}.get(name)
                if column and not row[column]:
                    row[column] = ancestor.get('n', '')
        rows.append(row)
    def order(row):
        line = str(row['line'])
        return ({'error': 0, 'warning': 1, 'info': 2}.get(row['severity'], 3),
                int(line) if line.isdigit() else 0, row['check'], row['xml_id'])
    return sorted(rows, key=order)


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def _is_transient_network_failure(record, findings):
    """Return True when image_network failed solely due to socket/read timeouts."""
    net = (record.get('executions') or {}).get('image_network')
    if not isinstance(net, dict) or net.get('status') in {'passed', 'skipped', 'not-applicable', None}:
        return False
    net_findings = [
        row for row in findings
        if row.get('category') == 'resources'
        and row.get('check') in {'graphic_connectivity', 'graphic_http_content_type'}
    ]
    if not net_findings:
        return False
    for row in net_findings:
        if row.get('check') != 'graphic_connectivity':
            return False
        msg = str(row.get('message') or '').lower()
        if 'timed out' not in msg and 'timeout' not in msg:
            return False
    return True


def validate_work(work, *, root, manifest, output, check_network, network_retries=0, retry_delay=2.0):
    """Contain native failures in a worker; retain evidence of a failed consumer."""
    attempts = 1 + (max(0, int(network_retries)) if check_network else 0)
    last = None
    for attempt in range(1, attempts + 1):
        last = _validate_work_once(work, root=root, manifest=manifest, output=output, check_network=check_network)
        if attempt >= attempts or not _is_transient_network_failure(last.record, last.findings):
            return last
        print(f'  transient image_network timeout on {work["key"]} (attempt {attempt}/{attempts}); retrying...', flush=True)
        if retry_delay > 0:
            time.sleep(retry_delay)
    return last


def _validate_work_once(work, *, root, manifest, output, check_network):
    """Run a single validation worker subprocess."""
    directory = output / work['key']
    directory.mkdir(parents=True, exist_ok=True)
    # A worker failing before its first checkpoint must never reuse old results.
    for name in ['run.json', 'findings.json', 'general/run.json']:
        (directory / name).unlink(missing_ok=True)
    arguments = [sys.executable, str(root / 'scripts/validate_corpus.py'),
                 '--manifest', str(manifest), '--work', work['key'], '--mode', 'review',
                 '--output-dir', str(directory), '--verovio', '--camat-parse',
                 '--editorial-diagnostics', '--group-diagnostics']
    if check_network:
        arguments.append('--network')
    with (directory / 'worker.log').open('w', encoding='utf-8') as log:
        process = subprocess.run(arguments, cwd=root, stdout=log, stderr=subprocess.STDOUT)
    if not (directory / 'run.json').is_file():
        raise RuntimeError(f'{work["key"]}: worker produced no new run record; inspect {directory / "worker.log"}. Shared reports retained.')
    record = json.loads((directory / 'run.json').read_text())
    recovered = None
    if record.get('completion_status') != 'completed':
        progress_path = directory / 'general/run.json'
        progress = json.loads(progress_path.read_text()) if progress_path.is_file() else {}
        if process.returncode >= 0 or progress.get('active_check') != 'camat_parse':
            raise RuntimeError(f'{work["key"]}: worker exited {process.returncode}; inspect {directory / "worker.log"}. Shared reports retained.')
        # This observed native parser failure cannot be caught inside Python.
        # Rerun every other check, preserving the crashed attempt and its signal.
        archive = directory.with_name(directory.name + '-crashed-attempt')
        if archive.exists():
            archive = archive.with_name(archive.name + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
        directory.rename(archive)
        directory.mkdir()
        arguments.remove('--camat-parse')
        with (directory / 'worker.log').open('w', encoding='utf-8') as log:
            retry = subprocess.run(arguments, cwd=root, stdout=log, stderr=subprocess.STDOUT)
        record = json.loads((directory / 'run.json').read_text())
        if record.get('completion_status') != 'completed':
            raise RuntimeError(f'{work["key"]}: recovery worker exited {retry.returncode}; shared reports retained.')
        recovered = (signal.Signals(-process.returncode).name, archive.relative_to(root).as_posix())
    findings = json.loads((directory / 'findings.json').read_text())
    if recovered:
        native_signal, evidence = recovered
        message = (f'CAMAT consumer parsing terminated with {native_signal}. All other checks were rerun '
                   f'in a fresh process; CAMAT parsing remains incomplete. Crash evidence: {evidence}/worker.log.')
        findings.append({'severity': 'error', 'category': 'execution', 'origin': 'CAMAT',
                         'check': 'camat_parse_native_crash', 'file': work['file'], 'message': message})
        record['executions']['camat_parse'] = {
            'requested': True, 'required': False, 'status': 'execution-error', 'running': False,
            'findings_count': 1, 'reason': message, 'native_signal': native_signal,
            'recovery': 'Other checks rerun with consumer parsing disabled.',
        }
        record['options']['check_camat_parse'] = True
        record['consumer_diagnostics'] = 'incomplete'
        record['native_crash_recovery'] = {'signal': native_signal, 'evidence_directory': evidence}
        (directory / 'run.json').write_text(json.dumps(record, indent=2, ensure_ascii=False) + '\n')
        (directory / 'findings.json').write_text(json.dumps(findings, indent=2, ensure_ascii=False) + '\n')
        write_csv(directory / 'findings.csv', [{key: row.get(key, '') for key in COLUMNS} for row in findings])
    return SimpleNamespace(record=record, findings=findings,
                           passed=record['conformance'] == record['required_checks_status'] == 'passed')


def refresh_reports(*, root=ROOT, manifest=None, output_dir=None, check_network=False, full=False, network_retries=0):
    """Validate all editorial selections before replacing the shared report set.

    Validation errors remain in refreshed reports and return exit code 1.
    An interrupted/raised validation leaves the previous shared report set intact;
    an export failing partway restores the files it replaced from the backup.
    """
    root = Path(root).resolve()
    manifest = Path(manifest or root / 'validation/editorial-works.json').resolve()
    output = Path(output_dir or root / 'validation/runs/editorial').resolve()
    plan = plan_corpus_validation(root=root, manifest=manifest, mode='review', output_dir=output)
    if plan['unlisted_files']:
        raise ValueError('Add all assembled work-directory MEI to the editorial list before refreshing reports: '
                         + ', '.join(str(p.relative_to(root)) for p in plan['unlisted_files']))
    before = {path: digest(path) for path in plan['files']}
    if any(not (root / work['file']).is_file() for work in plan['works']):
        raise ValueError('Editorial work list contains a missing score.')

    xmllint_version = _xmllint_version()
    identity_bundle = current_toolchain_identity(root=root, xmllint_version=xmllint_version)
    global_fp, fingerprint_payload = compute_global_fingerprint(
        plan, identity_bundle, root=root, check_network=check_network,
    )
    previous = None
    if not full and not check_network:
        previous = _previous_summary(root)
    prev_works = {}
    if isinstance(previous, dict) and isinstance(previous.get('works'), list):
        for item in previous.get('works') or []:
            if isinstance(item, dict) and item.get('work_key'):
                prev_works[item['work_key']] = item
    prev_completed_date = _parse_iso_date((previous or {}).get('completed_utc'))
    reuse_allowed = (
        not full
        and not check_network
        and _cache_header_matches(previous, identity_bundle, fingerprint_payload, global_fp)
    )

    completed = []
    identity = identity_bundle['camat']
    failed = False
    reused = 0
    validated = 0
    last_record = None
    seen_live_camat = None
    for index, work in enumerate(plan['works'], 1):
        print(f'[{index}/{len(plan["works"])}] {work["key"]}', flush=True)
        destination = report_path(root, work)
        dest_rel = destination.relative_to(root).as_posix() if destination.is_relative_to(root) else destination.as_posix()
        input_sha = before[root / work['file']]
        work_fp = compute_work_fingerprint(
            work, toolchain_fingerprint=global_fp, input_sha256=input_sha, report_file=dest_rel, root=root,
        )
        prev_entry = prev_works.get(work['key'])
        if reuse_allowed and _work_cache_eligible(
            prev_entry,
            work=work,
            work_fp=work_fp,
            input_sha256=input_sha,
            dest_rel=dest_rel,
            destination=destination,
            work_obj=work,
            prev_completed_date=prev_completed_date,
        ):
            staged = output / 'export' / destination.name
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(destination, staged)
            staged_digest = digest(staged)
            if staged_digest == prev_entry.get('report_sha256'):
                entry = dict(prev_entry)
                entry['work_fingerprint'] = work_fp
                completed.append((destination, staged, entry))
                failed = _cached_entry_failed(entry) or failed
                reused += 1
                print(f'  cache hit; MEI: {entry["mei_conformance"]}; consumers: {entry["consumer_diagnostics"]}; '
                      f'DdT: {entry["ddt_publication_acceptance"]}', flush=True)
                continue

        validate_kwargs = {'root': root, 'manifest': manifest, 'output': output, 'check_network': check_network}
        if check_network and network_retries:
            validate_kwargs['network_retries'] = network_retries
        result = validate_work(work, **validate_kwargs)
        record = result.record
        last_record = record
        record_camat = record.get('camat') or {}
        if record_camat:
            live_camat = {key: record_camat.get(key) for key in
                          ('module_version', 'distribution_version', 'git_branch', 'git_commit', 'source_tree_sha256')}
            live_camat['working_tree_dirty'] = bool(record_camat.get('git_status') or record_camat.get('working_tree_dirty'))
            # Stubbed unit-test records may omit CAMAT identity; only compare populated live records.
            if any(live_camat.get(key) for key in ('module_version', 'source_tree_sha256', 'git_commit')):
                if seen_live_camat is None:
                    seen_live_camat = live_camat
                elif live_camat != seen_live_camat:
                    raise RuntimeError('CAMAT changed during refresh; previous shared reports retained.')
                if (
                    identity.get('source_tree_sha256')
                    and live_camat.get('source_tree_sha256')
                    and identity.get('source_tree_sha256') != live_camat.get('source_tree_sha256')
                ):
                    raise RuntimeError('CAMAT changed during refresh; previous shared reports retained.')
        rows = editorial_rows(result, work, root)
        staged = output / 'export' / destination.name
        write_csv(staged, rows)
        inputs = record.get('inputs') or []
        if inputs and any(item.get('sha256_before') != before.get(Path(item['path'])) for item in inputs if item.get('path')):
            raise RuntimeError('Worker input hashes differ from this refresh; previous shared reports retained.')
        entry = {
            'work_key': work['key'], 'input_file': work['file'], 'input_sha256': input_sha,
            'report_file': dest_rel, 'report_sha256': digest(staged),
            'work_fingerprint': work_fp,
            'completion_status': record.get('completion_status', 'completed'),
            'mei_conformance': record.get('mei_conformance', 'passed' if result.passed else 'failed'),
            'consumer_diagnostics': record.get('consumer_diagnostics', 'passed'),
            'ddt_publication_acceptance': (record.get('ddt') or {}).get('publication_acceptance', 'needs-review'),
            'input_unchanged': all(item.get('unchanged', True) for item in inputs) if inputs else True,
            'findings': dict(Counter(row['severity'] for row in rows)),
            'checks': {name: {key: value for key, value in execution.items()
                             if key in {'requested', 'required', 'status', 'findings_count', 'reason'}}
                       for name, execution in (record.get('executions') or {}).items()},
        }
        if record.get('native_crash_recovery'):
            entry['native_crash_recovery'] = record['native_crash_recovery']
        completed.append((destination, staged, entry))
        try:
            failed = bool(corpus_exit_code(result)) or entry['consumer_diagnostics'] != 'passed' or failed
        except Exception:
            failed = _cached_entry_failed(entry) or failed
        validated += 1
        print(f'  MEI: {entry["mei_conformance"]}; consumers: {entry["consumer_diagnostics"]}; '
              f'DdT: {entry["ddt_publication_acceptance"]}; findings: {len(rows)}', flush=True)
    if any(digest(path) != checksum for path, checksum in before.items()):
        raise RuntimeError('MEI changed during refresh; previous shared reports retained.')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    summary_path = root / 'validation/editorial-reports.json'
    backup = root / 'validation/report-backups' / stamp
    targets = [*(p for p, _, _ in completed), summary_path]
    if len({p.name for p in targets}) != len(targets):
        raise RuntimeError('Two reports share a file name in the flat backup; previous shared reports retained.')
    backup.mkdir(parents=True, exist_ok=True)
    for destination in targets:
        if destination.exists():
            shutil.copy2(destination, backup / destination.name)
    schema_path = plan.get('schema')
    profile_path = plan.get('profile_path')
    source_files = [manifest]
    if profile_path:
        source_files.append(Path(profile_path))
    for rel in ('validation/rules.py', 'scripts/validate_corpus.py', 'scripts/refresh_editorial_reports.py'):
        source_files.append(root / rel)
    sources = {}
    for path in source_files:
        path = Path(path)
        if path.is_file():
            try:
                sources[path.relative_to(root).as_posix()] = digest(path)
            except ValueError:
                sources[str(path)] = digest(path)
    recorded_options = fingerprint_payload['options']
    summary = {
        'format_version': 1, 'completed_utc': datetime.now(timezone.utc).isoformat(),
        'purpose': 'Shared editorial findings for all assembled works; not publication sign-off.',
        'camat': identity, 'dependency_versions': identity_bundle['dependency_versions'],
        'schema': fingerprint_payload['schema'] if fingerprint_payload['schema'].get('file') or not schema_path else {
            'file': Path(schema_path).relative_to(root).as_posix() if Path(schema_path).is_relative_to(root) else str(schema_path),
            'sha256': digest(schema_path) if Path(schema_path).is_file() else '',
        },
        'sources': sources,
        'options': recorded_options,
        'works': [entry for _, _, entry in completed],
        'cache_version': CACHE_VERSION,
        'toolchain_fingerprint': global_fp,
        'cache_stats': {'reused': reused, 'validated': validated, 'full': bool(full or check_network)},
    }
    touched = []
    try:
        for destination, staged, _ in completed:
            touched.append(destination)
            shutil.copyfile(staged, destination)
        touched.append(summary_path)
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    except BaseException as error:
        # Undo a partial export so the CSVs and their provenance stay in step.
        for destination in touched:
            saved = backup / destination.name
            if saved.exists():
                shutil.copy2(saved, destination)
            else:
                destination.unlink(missing_ok=True)
        error.add_note(f'Export failed; previous shared reports restored from {backup.relative_to(root)}.')
        raise
    print(f'Refreshed {len(completed)} tracked editorial reports. Provenance: validation/editorial-reports.json', flush=True)
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=ROOT / 'validation/editorial-works.json')
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'validation/runs/editorial')
    parser.add_argument('--network', action='store_true', help='Also fetch/check HTTP image targets.')
    parser.add_argument('--network-retries', type=int, default=4,
                        help='Retries per work when --network hits transient graphic_connectivity timeouts (default: 4).')
    parser.add_argument('--full', action='store_true', help='Revalidate every selected work; never reuse cached report entries.')
    parser.add_argument('--no-cache', action='store_true', help='Alias for --full: bypass incremental report reuse.')
    args = parser.parse_args(argv)
    return refresh_reports(
        manifest=args.manifest,
        output_dir=args.output_dir,
        check_network=args.network,
        full=bool(args.full or args.no_cache),
        network_retries=args.network_retries if args.network else 0,
    )


if __name__ == '__main__':
    raise SystemExit(main())
