from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def module():
    spec = importlib.util.spec_from_file_location('ddt_editorial', ROOT / 'scripts/refresh_editorial_reports.py')
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def test_review_only_manifest_cannot_be_used_for_release():
    m = module()
    with pytest.raises(ValueError, match='review-only'):
        m.plan_corpus_validation(manifest=ROOT / 'validation/editorial-works.json', mode='release')


def test_export_retains_global_execution_errors_and_locates_editorial_events(tmp_path):
    m = module()
    path = tmp_path / 'score.mei'
    path.write_text('<mei xmlns="http://www.music-encoding.org/ns/mei">\n'
                    '<music><measure n="12"><staff n="2"><layer n="1">\n'
                    '<note xml:id="n1"/>\n</layer></staff></measure></music></mei>')
    work = {'file': 'score.mei'}
    result = SimpleNamespace(findings=[
        {'severity': 'error', 'category': 'execution', 'check': 'schematron_execution', 'message': 'Missing validator'},
        {'severity': 'warning', 'origin': 'DdT_1_vol_1', 'check': 'ddt.event_ids',
         'xml_id': 'n1', 'file': str(path), 'message': 'Review event'},
    ])
    rows = m.editorial_rows(result, work, tmp_path)
    assert rows[0]['file'] == 'score.mei' and rows[0]['severity'] == 'error'
    event = rows[1]
    assert (event['line'], event['measure_n'], event['staff_n'], event['layer_n']) == (3, '12', '2', '1')
    destination = tmp_path / 'report.csv'
    m.write_csv(destination, rows)
    saved = list(csv.DictReader(destination.open()))
    assert saved[1]['origin'] == 'DdT_1_vol_1'
    assert str(tmp_path) not in destination.read_text()
    assert b'\r\n' not in destination.read_bytes()


def test_raised_validation_does_not_replace_existing_shared_reports(tmp_path, monkeypatch):
    m = module()
    path = tmp_path / 'score.mei'
    path.write_text('<mei/>')
    work = {'key': 'score', 'file': 'score.mei'}
    plan = {'works': [work], 'files': [path], 'unlisted_files': []}
    monkeypatch.setattr(m, 'plan_corpus_validation', lambda **kw: plan)

    def fail(*args, **kw):
        raise RuntimeError('validator crashed')

    monkeypatch.setattr(m, 'validate_work', fail)
    report = m.report_path(tmp_path, work)
    report.write_text('working report\n')
    with pytest.raises(RuntimeError, match='validator crashed'):
        m.refresh_reports(root=tmp_path)
    assert report.read_text() == 'working report\n'


def test_export_failing_partway_restores_reports_and_provenance(tmp_path, monkeypatch):
    m = module()
    works = [{'key': key, 'file': f'{key}.mei'} for key in ('first', 'added', 'last')]
    scores = [tmp_path / work['file'] for work in works]
    for path in [*scores, tmp_path / 'schema.rng', tmp_path / 'profile.json',
                 tmp_path / 'validation/editorial-works.json', tmp_path / 'validation/rules.py',
                 tmp_path / 'scripts/validate_corpus.py', tmp_path / 'scripts/refresh_editorial_reports.py']:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('<mei/>')
    plan = {'works': works, 'files': scores, 'unlisted_files': [],
            'schema': tmp_path / 'schema.rng', 'profile_path': tmp_path / 'profile.json'}
    monkeypatch.setattr(m, 'plan_corpus_validation', lambda **kw: plan)

    def validated(work, **kw):
        path = tmp_path / work['file']
        record = {'camat': {}, 'completion_status': 'completed', 'mei_conformance': 'passed',
                  'consumer_diagnostics': 'passed', 'executions': {}, 'options': {}, 'dependency_versions': {},
                  'ddt': {'mode': 'review', 'publication_acceptance': 'needs-review'},
                  'inputs': [{'path': str(path), 'sha256_before': m.digest(path), 'unchanged': True}]}
        return SimpleNamespace(record=record, findings=[], passed=True)

    monkeypatch.setattr(m, 'validate_work', validated)
    first, added, last = (m.report_path(tmp_path, work) for work in works)
    summary = tmp_path / 'validation/editorial-reports.json'
    previous = {first: 'old first\n', last: 'old last\n', summary: '{"old": true}\n'}
    for path, text in previous.items():
        path.write_text(text)
    real_copyfile = m.shutil.copyfile
    seen = []

    def copy_then_fail(source, target, **kw):
        if Path(target) == last and not seen:
            seen.append((first.read_text(), added.exists()))
            Path(target).write_text('partial')
            raise OSError('disk full')
        return real_copyfile(source, target, **kw)

    monkeypatch.setattr(m.shutil, 'copyfile', copy_then_fail)
    with pytest.raises(OSError, match='disk full'):
        m.refresh_reports(root=tmp_path)
    assert seen == [(','.join(m.COLUMNS) + '\n', True)]
    assert {path: path.read_text() for path in previous} == previous
    assert not added.exists()


def test_validate_work_retries_only_transient_network_timeouts(tmp_path, monkeypatch):
    m = module()
    work = {'key': 'demo', 'file': 'demo.mei'}
    timeout_finding = {
        'category': 'resources', 'check': 'graphic_connectivity',
        'message': 'Image connectivity could not be established: The read operation timed out',
    }
    timeout_res = SimpleNamespace(
        record={'executions': {'image_network': {'status': 'failed'}}},
        findings=[timeout_finding],
        passed=True,
    )
    ok_res = SimpleNamespace(
        record={'executions': {'image_network': {'status': 'passed'}}},
        findings=[],
        passed=True,
    )
    non_retryable = [
        SimpleNamespace(
            record={'executions': {'image_network': {'status': 'failed'}}},
            findings=[{'category': 'resources', 'check': 'graphic_connectivity',
                       'message': 'Image connectivity could not be established: HTTP Error 404: Not Found'}],
            passed=True,
        ),
        SimpleNamespace(
            record={'executions': {'image_network': {'status': 'failed'}}},
            findings=[{'category': 'resources', 'check': 'graphic_connectivity',
                       'message': 'Image connectivity could not be established: HTTP Error 503: Service Unavailable'}],
            passed=True,
        ),
        SimpleNamespace(
            record={'executions': {'image_network': {'status': 'failed'}}},
            findings=[{'category': 'resources', 'check': 'graphic_connectivity',
                       'message': 'Image connectivity could not be established: <urlopen error [Errno -2] Name or service not known>'}],
            passed=True,
        ),
        SimpleNamespace(
            record={'executions': {'image_network': {'status': 'failed'}}},
            findings=[{'category': 'resources', 'check': 'graphic_http_content_type',
                       'message': 'Remote target did not identify itself as an image.'}],
            passed=True,
        ),
        SimpleNamespace(
            record={'executions': {'image_network': {'status': 'failed'}}},
            findings=[timeout_finding, {'category': 'resources', 'check': 'graphic_http_content_type',
                                        'message': 'Remote target did not identify itself as an image.'}],
            passed=True,
        ),
    ]

    # 1. Transient timeout recovers on retry.
    calls = []
    outcomes = [timeout_res, ok_res]
    monkeypatch.setattr(m, '_validate_work_once', lambda *a, **kw: (calls.append(1), outcomes.pop(0))[1])
    res = m.validate_work(work, root=tmp_path, manifest=tmp_path / 'm.json',
                          output=tmp_path / 'out', check_network=True, network_retries=2, retry_delay=0)
    assert res is ok_res
    assert len(calls) == 2

    # 2. Persistent timeout exhausts all attempts (1 + network_retries) and returns the last result.
    calls.clear()
    monkeypatch.setattr(m, '_validate_work_once', lambda *a, **kw: (calls.append(1), timeout_res)[1])
    res_exhausted = m.validate_work(work, root=tmp_path, manifest=tmp_path / 'm.json',
                                    output=tmp_path / 'out', check_network=True, network_retries=2, retry_delay=0)
    assert res_exhausted is timeout_res
    assert len(calls) == 3

    # 3. Non-timeout errors (4xx, 5xx, DNS, wrong content-type, mixed) fail fast without retry.
    for case in non_retryable:
        calls.clear()
        monkeypatch.setattr(m, '_validate_work_once', lambda *a, _c=case, **kw: (calls.append(1), _c)[1])
        got = m.validate_work(work, root=tmp_path, manifest=tmp_path / 'm.json',
                              output=tmp_path / 'out', check_network=True, network_retries=2, retry_delay=0)
        assert got is case
        assert len(calls) == 1

    # 4. check_network=False never retries even if network_retries > 0.
    calls.clear()
    monkeypatch.setattr(m, '_validate_work_once', lambda *a, **kw: (calls.append(1), timeout_res)[1])
    res_offline = m.validate_work(work, root=tmp_path, manifest=tmp_path / 'm.json',
                                  output=tmp_path / 'out', check_network=False, network_retries=2, retry_delay=0)
    assert res_offline is timeout_res
    assert len(calls) == 1
