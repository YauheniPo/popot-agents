"""Public contract for the persistent, dataset-scoped AX quarantine."""
from memory.health import HealthStore


def note(doc, text, **fields):
    return {'id': doc, 'text': text, 'record': fields}


def test_assignment_punctuation_is_not_part_of_the_setting(tmp_path):
    from popot_agents.worker.turn_memory import pack_recall
    store = HealthStore(tmp_path / 'health.db')
    docs = [note('a', 'AGENT_TEST_POSTGRES=1, PY_VERSION=3.12'),
            note('b', 'AGENT_TEST_POSTGRES=1. Try PY_VERSION=3.12.')]
    assert store.scan('u', 'ds', 'project', docs)['counts'] == {'active': 2}
    assert not any(r['warnings'] for r in pack_recall(docs)[1])
    docs.append(note('c', 'PY_VERSION=3.13.'))
    assert store.scan('u', 'ds', 'project', docs)['counts'] == {'disputed': 3}


def test_quarantine_survives_restart_and_manual_decisions_are_reversible(tmp_path):
    path = tmp_path / 'health.db'
    data = [note('a', 'CACHE_MODE=slow'), note('b', 'CACHE_MODE=fast'), note('c', 'Unrelated')]
    store = HealthStore(path)
    report = store.scan('owner', 'repo', 'project', data)
    assert report['counts'] == {'disputed': 2, 'active': 1}
    hits = [{'raw': {'document_id': d['id']}, 'text': d['text']} for d in data]
    store = HealthStore(path)
    assert store.filter('owner', 'repo', hits) == hits[2:]
    assert store.filter('other', 'repo', hits) == hits
    assert store.filter('owner', 'else', hits) == hits
    revision = report['items'][0]['revision']
    doc = report['items'][0]['id']
    store.decide('owner', 'repo', doc, revision, 'verify')
    assert len(store.filter('owner', 'repo', hits)) == 2
    import pytest
    with pytest.raises(ValueError):
        store.decide('owner', 'repo', doc, revision, 'archive')
    checked = store.scan('owner', 'repo', 'project', data)
    verified = next(n for n in checked['items'] if n['status']=='verified')
    store.decide('owner', 'repo', doc, verified['revision'], 'undo')
    assert store.filter('owner', 'repo', hits) == hits[2:]
    assert len(store.history('owner', 'repo', doc)) == 3


def test_source_bound_correction_is_safe_and_does_not_expose_original_metadata(tmp_path):
    store = HealthStore(tmp_path / 'health.db', local_projects=['example-service'])
    source = {'memory/config.json': {'AUTO_FEEDBACK': 'true'}}
    doc = note('a', 'Fact: AUTO_FEEDBACK=false', references=['memory/config.json'])
    hits = [{'raw': {'document_id': 'a', 'id': 'chunk', 'text': doc['text']},
             'text': doc['text'], 'metadata': {'old': 'false'}}]
    report = store.scan('user', 'ds', 'example-service', [doc], sources=source)
    assert report['counts'] == {'corrected': 1}
    selected = store.filter('user', 'ds', hits)
    assert selected[0]['text'] == 'Fact: AUTO_FEEDBACK=true'
    assert 'false' not in str(selected)
    assert 'false' in str(hits)
    store.scan('user', 'ds', 'example-service', [doc], sources={})
    assert not store.filter('user', 'ds', hits)
    assert store.scan('user', 'ds2', 'other', [doc], sources=source)['counts'] == {'active': 1}
    assert store.scan('user', 'ds3', 'popot-agents', [doc], sources=source)['counts'] == {'active': 1}
    assert HealthStore(tmp_path / 'isolated.db').scan(
        'user', 'ds', 'example-service', [doc], sources=source)['counts'] == {'active': 1}


def test_age_and_native_conflicts_are_quarantined_and_counted(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    docs = [note('a', 'Test passed', recorded_at='2024-01-01T12:00:00Z', memories=[{'kind':'check'}]),
            note('b', 'Uncertain assertion')]
    assert store.scan('user', 'ds', 'other', docs, {'b': 'region'})['counts'] == {'stale':1,'disputed':1}
    assert 'popot_health_documents{status="stale"} 1' in store.metrics('user')


def test_conflict_review_budget_persists_across_processes(tmp_path):
    db = tmp_path / 'ledger'
    assert HealthStore(db).reserve_review(100000)
    assert not HealthStore(db).reserve_review(186399)
    assert HealthStore(db).reserve_review(186400)


def test_archive_persists_when_other_evidence_disappears(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    doc = note('a', 'CACHE_MODE=slow')
    result = store.scan('u', 'ds', 'repo', [doc, note('b', 'CACHE_MODE=fast')])
    store.decide('u', 'ds', 'a', result['items'][0]['revision'], 'archive')
    checked = store.scan('u', 'ds', 'repo', [doc])
    assert checked['counts'] == {'archived': 1}
    assert not store.filter('u', 'ds', [{'text': 'unattributed'}])
    assert store.scan('u', 'ds', 'repo', [note('a', 'CACHE_MODE=updated')])['counts'] == {'active': 1}


def test_scheduled_review_only_tracks_new_evidence_and_survives_restart(tmp_path):
    db = tmp_path / 'ledger'
    store = HealthStore(db)
    docs = [note('a', 'Original')]
    store.scan('u', 'ds', 'repo', docs)
    assert not store.pending('u', 'ds', False)
    store.scan('u', 'ds', 'repo', docs + [note('b', 'New information')])
    version = store.pending('u', 'ds', False)
    assert version
    store.finish('u', 'ds', version, 'completed')
    assert not HealthStore(db).pending('u', 'ds', False)
    assert store.review('u', 'ds')['status'] == 'completed'
    assert store.review('other', 'ds') is None


def test_corrected_notes_can_be_held_and_reinstated_without_old_metadata(tmp_path):
    store = HealthStore(tmp_path / 'ledger', local_projects=['popot-agents'])
    notes = [note('a', 'Fact: Python 3.11 is used in CI.', references=['.github/workflows/ci.yml'])]
    source = {'.github/workflows/ci.yml': {'python-version': '3.12'}}
    hits = [{'raw': {'document_id': 'a', 'id': 'first'}}, {'raw': {'document_id': 'a', 'id': 'second'}}]
    report = store.scan('u', 'ds', 'popot-agents', notes, sources=source)
    store.decide('u', 'ds', 'a', report['items'][0]['revision'], 'hold')
    held = store.scan('u', 'ds', 'popot-agents', notes, sources=source)
    assert not store.filter('u', 'ds', hits)
    store.decide('u', 'ds', 'a', held['items'][0]['revision'], 'undo')
    assert [h['text'] for h in store.filter('u', 'ds', hits)] == ['Fact: Python 3.12 is used in CI.']
    metrics = store.metrics('u')
    assert 'popot_health_decisions_total{status="corrected"} 2' in metrics
    assert 'popot_health_documents{status="corrected"} 1' in metrics
    assert 'popot_health_corrections_total 1\n' in metrics
    assert '3.11' not in metrics


def test_isolated_cognee_blocks_disputes_and_returns_only_current_settings():
    import json
    import os
    import pytest
    if os.getenv('COGNEE_HEALTH_TEST') != '1':
        pytest.skip('requires local Cognee image and populated embedding cache')
    from evals.memory_quality import isolated_cognee

    with isolated_cognee() as client:
        for value in ('slow', 'fast'):
            client.remember('CACHE_MODE=' + value, run_in_background=False)
        client.remember(json.dumps({
            'project': 'popot-agents', 'references': ['.github/workflows/ci.yml'],
            'memories': [{'kind': 'fact', 'text': 'Python 0.1 is used in CI.'}],
        }), run_in_background=False)
        for mode in ('CHUNKS', 'GRAPH_COMPLETION', 'HYBRID'):
            result = client.recall('CACHE_MODE and Python in CI', mode=mode, details=True)
            assert result['mode'] == mode
            hits = result['hits']
            assert len(hits) == 1
            assert 'Python 0.1' not in str(hits)
            assert 'CACHE_MODE' not in str(hits)
            assert hits[0]['raw']['external_metadata']['popot_memory']['record']['trust'] == 'source-corrected'
            if mode == 'HYBRID':
                assert hits[0]['retrieval'] == 'all'

        for detail in ('First remedy', 'Second remedy'):
            client.remember(json.dumps({
                'project': 'popot-agents', 'references': ['src/demo.py'],
                'memories': [{'kind': 'rule', 'text': 'Shared build rule'},
                             {'kind': 'fix', 'text': detail}],
            }), run_in_background=False)
        hits = client.recall('Shared build rule first second remedy', mode='HYBRID')
        merged, = [h for h in hits if 'Shared build rule' in h['text']]
        assert merged['text'].count('Shared build rule') == 1
        assert all(t in merged['text'] for t in ('First remedy', 'Second remedy'))
        assert len(merged['raw']['external_metadata']['popot_memory']['record']['sources']) == 2


def test_inventory_distinguishes_replacements_from_unrelated_writes(tmp_path):
    path = tmp_path / 'ledger'
    store = HealthStore(path)
    original = {'repo': {'a': 'hash1', 'b': 'hash2', 'c': 'hash3'}, 'other': {'a': 'hash4'}}
    store.inventory('user', original, 5, {})
    baseline = store.metrics('user')
    assert 'popot_health_inventory_documents 4\n' in baseline
    assert 'popot_health_inventory_notes 5\n' in baseline
    assert 'popot_health_document_changes_total{change="created"} 0\n' in baseline

    store.inventory('user', {'repo': {'b': 'edit', 'new': 'hash5'}, 'other': {'a': 'hash4'}}, 3, {})
    assert 'popot_health_unreplaced_documents 2\n' in store.metrics('user')
    # A later reindex explicitly links the old ID. Another dataset cannot claim it.
    updated = {'repo': {'b': 'edit', 'new': 'hash5', 'copy': 'hash6'}, 'other': {'linked': 'hash7', 'a': 'hash4'}}
    links = {('repo', 'copy'): 'a', ('other', 'linked'): 'c'}
    for _ in range(2):
        HealthStore(path).inventory('user', updated, 6, links)
    report = store.metrics('user')
    for change, count in [('created', 3), ('deleted', 2), ('replaced', 1), ('edited', 1)]:
        assert f'popot_health_document_changes_total{{change="{change}"}} {count}\n' in report
    assert 'popot_health_unreplaced_documents 1\n' in report
    assert 'repo' not in report
    assert 'hash1' not in report
    assert 'popot_health_inventory_documents' not in store.metrics('other')


def test_inventory_tracks_whole_dataset_removal_and_restoration(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    store.inventory('u', {'ds': {'a': '1', 'b': '2'}}, 2, {})
    store.inventory('u', {}, 0, {})
    store.inventory('u', {'ds': {'a': '1', 'c': '3'}}, 2, {('ds', 'c'): 'b'})
    report = store.metrics('u')
    assert 'popot_health_unreplaced_documents 0\n' in report
    assert 'popot_health_document_changes_total{change="replaced"} 2\n' in report
    assert 'popot_health_document_changes_total{change="deleted"} 2\n' in report


def test_inventory_links_only_new_documents_once_in_the_same_scan(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    store.inventory('u', {'ds': {'a': '1', 'b': '2'}}, 0, {})
    store.inventory('u', {'ds': {'c': '3', 'd': '4'}}, 0, {('ds', 'c'): 'a', ('ds', 'd'): 'a'})
    report = store.metrics('u')
    assert 'popot_health_unreplaced_documents 1\n' in report
    assert 'popot_health_document_changes_total{change="replaced"} 1\n' in report


def test_archived_documents_are_scoped_and_reversible(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    docs = [note('a', 'Historical snapshot'), note('b', 'Keep')]
    store.scan('user', 'ds', 'project', docs)
    rev = store.history('user', 'ds', 'a')[0]['revision']
    store.decide('user', 'ds', 'a', rev, 'archive')
    assert store.archived('user', 'ds') == ['a']
    assert store.archived('other', 'ds') == []
    assert store.archived('user', 'other') == []
    rev = store.history('user', 'ds', 'a')[0]['revision']
    store.decide('user', 'ds', 'a', rev, 'undo')
    assert store.archived('user', 'ds') == []


def capture(doc, text, kind='fact', date='2026-01-01'):
    return {**note(doc, text, recorded_at=date + 'T12:00:00Z', task_status='completed',
                   project='project', memories=[{'kind': kind, 'text': text}]), 'attributable': True}


def test_curation_archives_only_expired_checks_and_full_duplicates_and_respects_undo(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    mixed = capture('mixed', 'Check and fix', 'check')
    mixed['record']['memories'].append({'kind': 'fix', 'text': 'Important fix'})
    docs = [capture('old', 'result', 'check'), mixed, capture('a', 'same'),
            capture('b', 'same', date='2026-01-02'), note('manual', 'same')]
    store.scan('user', 'ds', 'project', docs)
    store.curate('user', 'ds', docs)
    assert set(store.archived('user', 'ds')) == {'a', 'old'}
    for doc in ('a', 'old'):
        rev = store.history('user', 'ds', doc)[0]['revision']
        store.decide('user', 'ds', doc, rev, 'undo')
    store.scan('user', 'ds', 'project', docs)
    store.curate('user', 'ds', docs)
    assert not store.archived('user', 'ds')
    assert not store.archived('other', 'ds')


def test_undo_survives_reclassification_and_restart_for_the_same_content(tmp_path):
    from datetime import datetime, timezone
    from unittest.mock import patch

    path = tmp_path / 'health.db'
    store = HealthStore(path)
    docs = [capture('a', 'original result', 'check')]
    with patch('memory.health.datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 1, 10, tzinfo=timezone.utc)
        assert store.scan('u', 'ds', 'project', docs)['counts'] == {'active': 1}
        store.curate('u', 'ds', docs)
        assert store.archived('u', 'ds') == ['a']
        store.decide('u', 'ds', 'a', store.history('u', 'ds', 'a')[0]['revision'], 'undo')

        store = HealthStore(path)
        clock.now.return_value = datetime(2026, 2, 2, tzinfo=timezone.utc)
        assert store.scan('u', 'ds', 'project', docs)['counts'] == {'stale': 1}
        store.curate('u', 'ds', docs)
        assert store.archived('u', 'ds') == []

        changed = [capture('a', 'updated result', 'check')]
        store.scan('u', 'ds', 'project', changed)
        store.curate('u', 'ds', changed)
        assert store.archived('u', 'ds') == ['a']


def test_model_requires_live_survivor_in_same_scope_and_protects_decisions(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    docs = [capture('a', 'first'), capture('b', 'second'), capture('c', 'third'),
            capture('protected', 'policy', 'decision'), capture('d', 'different')]
    store.scan('u', 'ds', 'project', docs)
    batch = store.curate('u', 'ds', docs)
    assert 'protected' not in batch
    assert store.apply_review('u', 'other', batch, [('a', 'b')]) == 0
    store.decide('u', 'ds', 'c', batch['c']['revision'], 'hold')
    assert store.apply_review('u', 'ds', batch, [('a', 'c')]) == 0
    batch = store.curate('u', 'ds', docs)
    assert store.apply_review('u', 'ds', batch, [('a', 'b'), ('b', 'a'), ('d', 'missing')]) == 0
    assert store.apply_review('u', 'ds', batch, [('a', 'b')]) == 1
    assert store.archived('u', 'ds') == ['a']
    assert not store.curate('u', 'ds', docs)


def test_model_cannot_discard_diagnostics_or_use_other_pull_requests(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    mixed = capture('mixed', 'Check and failure')
    mixed['record']['memories'].append({'kind': 'failure', 'text': 'Missing base'})
    target = capture('target', 'Last report')
    unrelated = capture('other', 'Another report')
    unrelated['record']['references'] = ['https://github.com/o/r/pull/2']
    docs = [mixed, target, unrelated, capture('later', 'Later', date='2026-01-02')]
    store.scan('u', 'ds', 'project', docs)
    batch = store.curate('u', 'ds', docs)
    pairs = [('mixed', 'target'), ('other', 'target'), ('later', 'target')]
    assert store.apply_review('u', 'ds', batch, pairs) == 0
    assert store.archived('u', 'ds') == []


def test_archived_setting_does_not_quarantine_live_setting(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    docs = [note('a', 'CACHE_MODE=slow'), note('b', 'CACHE_MODE=fast')]
    report = store.scan('u', 'ds', 'repo', docs)
    store.decide('u', 'ds', 'a', report['items'][0]['revision'], 'archive')
    assert store.scan('u', 'ds', 'repo', docs)['counts'] == {'archived': 1, 'active': 1}


def test_age_does_not_archive_manually_approved_check_after_rescan(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    docs = [capture('a', 'Historical check', 'check')]
    report = store.scan('u', 'ds', 'project', docs, {'a': 'result'})
    store.decide('u', 'ds', 'a', report['items'][0]['revision'], 'verify')
    store.scan('u', 'ds', 'project', docs)
    store.curate('u', 'ds', docs)
    assert not store.archived('u', 'ds')
    changed = [capture('a', 'Different check', 'check')]
    store.scan('u', 'ds', 'project', changed)
    store.curate('u', 'ds', changed)
    assert store.archived('u', 'ds') == ['a']


def test_curation_compares_instants_and_rejects_undated_replacements(tmp_path):
    store = HealthStore(tmp_path / 'ledger')
    docs = [capture('a', 'Latest'), capture('b', 'Older'), capture('c', 'Unknown'),
            capture('d', 'Same'), capture('e', 'Same')]
    for doc, stamp in zip(docs, ['10:00:00Z', '11:00:00+02:00', '14:00:00', '10:00:00Z', '11:00:00+02:00']):
        doc['record']['recorded_at'] = '2026-03-01T' + stamp
    store.scan('u', 'ds', 'project', docs)
    batch = store.curate('u', 'ds', docs)
    assert store.archived('u', 'ds') == ['e']
    assert store.apply_review('u', 'ds', batch, [('a', 'b')]) == 0
    assert store.apply_review('u', 'ds', batch, [('a', 'c')]) == 0
    assert store.apply_review('u', 'ds', batch, [('b', 'a')]) == 1


def test_review_rejects_changed_scope_and_timestamp(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    for field, value in [('references', ['https://github.com/o/r/pull/2']), ('recorded_at', '2026-03-01T00:00:00Z')]:
        docs = [capture('a', 'first'), capture('b', 'second')]
        store.scan('u', field, 'project', docs)
        batch = store.curate('u', field, docs)
        assert set(batch) == {'a', 'b'}
        docs[0]['record'][field] = value
        store.scan('u', field, 'project', docs)
        assert store.apply_review('u', field, batch, [('a', 'b')]) == 0
        assert not store.archived('u', field)


def test_oversized_document_is_not_archived_by_curation(tmp_path):
    store = HealthStore(tmp_path / 'health.db')
    big = capture('big', 'x' * 2600)
    store.scan('user', 'ds', 'project', [big])
    store.curate('user', 'ds', [big])
    assert not store.archived('user', 'ds')
