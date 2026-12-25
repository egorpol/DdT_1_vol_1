from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/publication_profile.mei'


def module(name):
    spec = importlib.util.spec_from_file_location('ddt_' + name, ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def build_test_corpus(tmp_path: Path) -> tuple[Path, dict]:
    test_root = tmp_path / 'corpus'
    manifest = json.loads((ROOT / 'validation/works.json').read_text(encoding='utf-8'))
    manifest['scope'] = 'Test corpus (1 numbered work / 1 SSWV work).'
    manifest['works'] = [manifest['works'][0]]
    manifest['works'][0]['printed_page_range'] = {'from': '5', 'to': '6'}
    manifest['works'][0]['review'] = None
    mei_rel = manifest['works'][0]['file']
    for name in ('validation/profile.json', 'validation/rules.py', 'schemas/mei-CMN-5.1.rng'):
        dst = test_root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, dst)
    mei_dst = test_root / mei_rel
    mei_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURE, mei_dst)
    (test_root / 'validation/works.json').write_text(json.dumps(manifest), encoding='utf-8')
    return test_root, manifest


def test_empty_selection_and_report_input_overlap_are_rejected(tmp_path):
    corpus = module('validate_corpus')
    test_root, _ = build_test_corpus(tmp_path)
    with pytest.raises(ValueError, match='at least one'):
        corpus.plan_corpus_validation(root=test_root, work_keys=[])
    with pytest.raises(ValueError, match='must not contain'):
        corpus.plan_corpus_validation(root=test_root, output_dir=test_root)


def test_manifest_rejects_legacy_final_file_and_absolute_file(tmp_path):
    corpus = module('validate_corpus')
    test_root, manifest = build_test_corpus(tmp_path)
    work = manifest['works'][0]
    manifest_path = test_root / 'validation/works.json'
    work['final_file'] = None
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='final_file is obsolete'):
        corpus.plan_corpus_validation(root=test_root)
    del work['final_file']
    work['file'] = str(test_root / work['file'])
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='relative .mei path'):
        corpus.plan_corpus_validation(root=test_root)


def test_duplicate_manifest_file_and_escaped_schema_are_rejected(tmp_path):
    corpus = module('validate_corpus')
    test_root, manifest = build_test_corpus(tmp_path)
    extra = copy.deepcopy(manifest['works'][0])
    extra['key'] = 'another-identity-for-the-same-file'
    manifest['works'].append(extra)
    path = tmp_path / 'duplicate.json'
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='distinct MEI'):
        corpus.plan_corpus_validation(root=test_root, manifest=path)
    profile = json.loads((ROOT / 'validation/profile.json').read_text())
    profile['schema'] = '../outside.rng'
    ppath = tmp_path / 'profile.json'
    ppath.write_text(json.dumps(profile))
    with pytest.raises(ValueError, match='schema must stay'):
        corpus.plan_corpus_validation(root=test_root, profile=ppath)


def fake_general(monkeypatch, *, warning=False):
    from camat.mei_validation import DEFAULT_REQUIRED, ValidationResult
    import camat.mei_validation as shared
    called = {}

    def run(files, **options):
        called.update(options)
        findings = [{'severity': 'warning', 'category': 'schematron', 'check': 'schema-warning',
                     'message': 'Review this external reference.'}] if warning else []
        record = {
            'conformance': 'passed', 'required_checks_status': 'passed',
            'consumer_diagnostics': 'passed', 'completion_status': 'completed',
            'schema': {'sha256': hashlib.sha256(options['schema'].read_bytes()).hexdigest()},
            'inputs': [{'path': str(path), 'sha256_before': hashlib.sha256(path.read_bytes()).hexdigest()}
                       for path in files],
            'executions': {name: {'status': 'passed'} for name in DEFAULT_REQUIRED},
        }
        result = ValidationResult(findings, record)
        result.write(options['output_dir'])
        return result

    monkeypatch.setattr(shared, 'run_mei_validation', run)
    return called


def test_publication_warning_is_pending_in_review_not_waived(tmp_path, monkeypatch):
    corpus = module('validate_corpus')
    test_root, _ = build_test_corpus(tmp_path)
    fake_general(monkeypatch, warning=True)
    monkeypatch.setattr(corpus, 'edition_rows', lambda *a, **kw: [])
    result = corpus.run_corpus_validation(root=test_root, output_dir=tmp_path / 'run')
    assert result.record['mei_conformance'] == 'passed'
    assert result.record['ddt']['publication_acceptance'] == 'needs-review'
    assert result.record['ddt']['schematron_warnings_unwaived'] == 1
    assert any(row['check'] == 'ddt.schematron_warnings' for row in result.findings)
    assert corpus.corpus_exit_code(result) == 0


def test_release_forces_consumers_and_blocks_pending_warnings(tmp_path, monkeypatch):
    corpus = module('validate_corpus')
    test_root, _ = build_test_corpus(tmp_path)
    called = fake_general(monkeypatch, warning=True)
    monkeypatch.setattr(corpus, 'edition_rows', lambda *a, **kw: [])
    result = corpus.run_corpus_validation(root=test_root, mode='release', output_dir=tmp_path / 'run')
    assert called['check_verovio'] and called['check_camat_parse']
    assert {'verovio', 'camat_parse'} <= set(called['required_checks'])
    assert corpus.corpus_exit_code(result) == 1
    assert any(row['check'] == 'ddt.schematron_warnings' and row['severity'] == 'error' for row in result.findings)


def test_input_hashes_cover_the_local_policy_pass(tmp_path, monkeypatch):
    corpus = module('validate_corpus')
    test_root, _ = build_test_corpus(tmp_path)
    fake_general(monkeypatch)

    def accidental_write(work, *, root_dir, **kwargs):
        path = root_dir / work['file']
        path.write_bytes(path.read_bytes() + b'\n')
        return []

    monkeypatch.setattr(corpus, 'edition_rows', accidental_write)
    result = corpus.run_corpus_validation(root=test_root, output_dir=tmp_path / 'run')
    assert not result.record['inputs'][0]['unchanged']
    assert result.record['mei_conformance'] == 'failed'
    assert corpus.corpus_exit_code(result) == 1


def test_release_compares_selected_mei_with_the_immutable_commit(tmp_path, monkeypatch):
    corpus = module('validate_corpus')
    test_root, manifest = build_test_corpus(tmp_path / 'repo')
    mei = manifest['works'][0]['file']

    def git(*args):
        return subprocess.run(
            ['git', '-C', str(test_root.parent), '-c', 'user.name=Test',
             '-c', 'user.email=test@example.org', *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    git('init', '-q')
    git('add', '.')
    git('commit', '-qm', 'final MEI')
    fake_general(monkeypatch)
    monkeypatch.setattr(corpus, 'edition_rows', lambda *a, **kw: [])
    manifest['release_version'] = '9.9.9'

    def immutable_rows(reference):
        manifest['immutable_git_ref'] = reference
        (test_root / 'validation/works.json').write_text(json.dumps(manifest))
        result = corpus.run_corpus_validation(root=test_root, mode='release', output_dir=tmp_path / 'run')
        return [(row['check'], row.get('file')) for row in result.findings
                if row['check'] in {'ddt.immutable_commit', 'ddt.immutable_content', 'ddt.release_tag'}]

    commit, original = git('rev-parse', 'HEAD'), (test_root / mei).read_bytes()
    assert immutable_rows(commit) == [('ddt.release_tag', None)]
    git('add', '.')
    git('commit', '-qm', 'manifest')
    git('tag', '-a', '-m', 'release', 'v9.9.9')
    assert immutable_rows(commit) == []
    (test_root / mei).write_bytes(original + b'\n')
    assert immutable_rows(commit) == [('ddt.immutable_content', mei)]
    assert immutable_rows('0' * 40) == [('ddt.immutable_commit', None)]


def test_update_helper_targets_running_python_and_explicit_ref(monkeypatch):
    import sys
    update = module('update_camat')
    monkeypatch.setattr(update.importlib.util, 'find_spec', lambda name: object())
    command = update.update_commands(git_ref='v0.2.12')[0]
    assert command[0] == sys.executable
    assert '--force-reinstall' in command
    assert command[-1].endswith('@v0.2.12')


def test_manifest_scope_count_drift_fails_review_and_single_work_selection_passes(tmp_path, monkeypatch):
    corpus = module('validate_corpus')
    test_root, manifest = build_test_corpus(tmp_path)
    fake_general(monkeypatch)
    monkeypatch.setattr(corpus, 'edition_rows', lambda *a, **kw: [])

    # Stale scope counts fail loudly even in review mode.
    manifest['scope'] = 'Assembled works (30 numbered works / 41 SSWV works).'
    (test_root / 'validation/works.json').write_text(json.dumps(manifest), encoding='utf-8')
    stale = corpus.run_corpus_validation(root=test_root, output_dir=tmp_path / 'run_stale')
    scope_errs = [r for r in stale.findings if r['check'] == 'ddt.manifest_scope' and r['severity'] == 'error']
    assert len(scope_errs) == 2
    assert corpus.corpus_exit_code(stale) == 1

    # Split-numbered canons (2 numbered works / 3 SSWV works) stay clean even when selecting 1 --work.
    canon1 = copy.deepcopy(manifest['works'][0])
    canon1.update(key='part1_14_canon_01', catalogue='SSWV 115',
                  file='01_scheidt_tabulatura_nova_final/part1_14_canon_01_corr.mei')
    canon2 = copy.deepcopy(manifest['works'][0])
    canon2.update(key='part1_14_canon_02', catalogue='SSWV 116',
                  file='01_scheidt_tabulatura_nova_final/part1_14_canon_02_corr.mei')
    for extra in (canon1, canon2):
        shutil.copy2(FIXTURE, test_root / extra['file'])
    manifest['works'].extend([canon1, canon2])
    manifest['scope'] = 'Assembled works (2 numbered works / 3 SSWV works).'
    (test_root / 'validation/works.json').write_text(json.dumps(manifest), encoding='utf-8')
    clean = corpus.run_corpus_validation(
        root=test_root,
        work_keys=[manifest['works'][0]['key']],
        output_dir=tmp_path / 'run_clean',
    )
    assert not [r for r in clean.findings if r['check'] == 'ddt.manifest_scope']
    assert corpus.corpus_exit_code(clean) == 0
