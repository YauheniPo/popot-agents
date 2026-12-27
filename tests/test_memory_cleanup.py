"""Model review and user decisions on a quarantined version of AX memory."""
import pytest

from memory.health import HealthStore


WEEK = 7 * 86400


def record(key='doc'):
    return {'id': key, 'text': 'Fact: Old value\n\nFix: Rebuild', 'attributable': True,
            'record': {'project': 'project', 'task_status': 'completed',
                       'references': ['config.json'], 'recorded_at': '2025-01-01T00:00:00Z',
                       'memories': [{'kind': 'fact', 'text': 'Old value'}, {'kind': 'fix', 'text': 'Rebuild'}]}}


def prepare(store, doc, now=100):
    store.scan('u', 'ds', 'project', [doc], {doc['id']: 'config'})
    return store.enqueue('u', 'ds', 'project', [doc], now)


def test_seven_days_is_a_model_deadline_not_consent(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    job = prepare(store, doc)[0]
    assert store.resolve('u', 'ds', job, 'ask', 'Conflicting sources', [], 101)
    store = HealthStore(store.path)
    waiting = prepare(store, doc, 100 + WEEK)[0]
    assert waiting['deadline'] == 101 + WEEK
    assert not store.resolve('u', 'ds', waiting, 'delete', 'No evidence', [], 100 + WEEK)
    assert not store.resolve('u', 'ds', waiting, 'ask', 'again', [], 101 + WEEK)
    assert not store.resolve('u', 'ds', waiting, 'update', 'lose fix', [0], 101 + WEEK)
    assert store.resolve('u', 'ds', waiting, 'update', 'Old fact obsolete', [1], 101 + WEEK)
    assert not prepare(store, doc)
    hits = store.filter('u', 'ds', [{'raw': {'document_id': 'doc'}}])
    assert hits[0]['text'] == 'Fix: Rebuild'
    assert 'Old value' not in str(hits)


@pytest.mark.parametrize('action', ['keep', 'approve_delete'])
def test_user_decides_once_before_deadline(tmp_path, monkeypatch, action):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    job = prepare(store, doc)[0]
    assert store.resolve('u', 'ds', job, 'ask', 'Conflict', [], 101)
    args = ('u', 'ds', 'doc', job['revision'], action)
    monkeypatch.setattr('time.time', lambda: WEEK + 101)
    with pytest.raises(ValueError):
        store.decide(*args)
    monkeypatch.setattr('time.time', lambda: WEEK + 100)
    store.decide(*args)
    with pytest.raises(ValueError):
        store.decide(*args)
    assert not store.resolve('u', 'ds', job, 'delete', 'stale response', [], 102)
    jobs = prepare(store, doc)
    if action == 'keep':
        assert not jobs
        assert store.filter('u', 'ds', [{'raw': {'document_id': 'doc'}}])
    else:
        assert jobs[0]['state'] == 'approved'
        assert store.authorized('u', 'ds', jobs[0], doc)
        assert not store.authorized('other', 'ds', jobs[0], doc)
        assert not store.authorized('u', 'ds', jobs[0], dict(doc, attributable=False))


def test_skip_manual_foreign_and_untrusted_records(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    job = prepare(store, doc)[0]
    store.decide('u', 'ds', 'doc', job['revision'], 'archive')
    assert not prepare(store, doc)
    for k in ('decision', 'constraint'):
        other = record(k)
        other['record']['memories'][0]['kind'] = k
        assert not prepare(store, other)
    assert not prepare(store, dict(record('bad'), attributable=False))
    foreign = record('foreign')
    foreign['record']['project'] = 'another'
    assert not prepare(store, foreign)


def test_budgets_are_durable_and_independent(tmp_path):
    store = HealthStore(tmp_path / 'db')
    assert store.reserve_review(100)
    assert not store.reserve_memory_call(100, 0)
    assert store.reserve_memory_call(100, 1)
    assert not HealthStore(store.path).reserve_memory_call(101, 1)
    assert store.reserve_memory_call(100 + 86400, 1)


def test_opt_in_only_includes_the_present_archive_versions(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    job = prepare(store, doc)[0]
    store.decide('u', 'ds', 'doc', job['revision'], 'archive')
    assert not prepare(store, doc)
    assert store.include_existing('other') == 0
    assert store.include_existing('u') == 1
    assert not store.include_existing('u')
    job, = prepare(store, doc)
    store.decide('u', 'ds', 'doc', job['revision'], 'undo')
    rev = store.history('u', 'ds', 'doc')[0]['revision']
    store.decide('u', 'ds', 'doc', rev, 'archive')
    assert not prepare(store, doc)


def test_kept_note_stays_available_for_new_comparisons(tmp_path, monkeypatch):
    monkeypatch.setattr('memory.health.time.time', lambda: 102)
    store = HealthStore(tmp_path / 'db')
    doc = record()
    scope = ('u', 'ds', 'project')
    store.scan(*scope, [doc])
    store.include_existing('u')
    job, = store.enqueue(*scope, [doc], 100)
    assert store.resolve('u', 'ds', job, 'ask', 'Check', [], 101)
    store.decide('u', 'ds', 'doc', job['revision'], 'keep')
    other = record('other')
    other['text'] = 'Fact: Different value\n\nFix: Rebuild'
    other['record']['memories'][0]['text'] = 'Different value'
    docs = [doc, record('copy'), other]
    store.scan(*scope, docs)
    batch = store.curate('u', 'ds', docs, pool=True)
    assert store.archived('u', 'ds') == ['copy']
    assert set(batch) == {'doc', 'other'}
    assert not store.apply_review('u', 'ds', batch, [('doc', 'other')])


def test_local_semantic_neighbours_respect_scope_and_do_not_decide():
    from memory.retrieval import MultilingualRanker

    class Vector(float):
        def __matmul__(self, other):
            return self * other

    class Model:
        def embed(self, texts, batch_size):
            return map(Vector, texts)

    ranker = MultilingualRanker()
    pool = {str(i): {'scope': scope, 'text': value}
            for i, (scope, value) in enumerate([('a', '1'), ('a', '.97'), ('a', '.2'), ('b', '1')])}
    assert not ranker.similar_pairs(pool)
    ranker.model = Model()
    assert ranker.similar_pairs(pool) == {'0': '1', '1': '0'}
    assert all(set(item) == {'scope', 'text'} for item in pool.values())
    pool.update({str(i): {'scope': 'a', 'text': '.1'} for i in range(4, 130)})
    pool['130'] = {'scope': 'a', 'text': '1'}
    assert ranker.similar_pairs(pool)['0'] == '130'
    assert ranker.neighbours(['1'], ['.1'] * 129 + ['.9', '.98']) == [[130, 129]]


def test_same_claim_on_different_file_versions_is_not_an_exact_duplicate(tmp_path):
    store = HealthStore(tmp_path / 'db')
    docs = [record('before'), record('after')]
    for doc in docs:
        doc['record']['source_blobs'] = {'config.json': doc['id']}
    store.scan('u', 'ds', 'project', docs)
    batch = store.curate('u', 'ds', docs)
    assert not store.archived('u', 'ds')
    assert not store.apply_review('u', 'ds', batch, [('before', 'after')])


def test_new_deletions_always_wait_and_initial_review_preserves_constraints(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    doc['record']['memories'][1]['kind'] = 'constraint'
    assert not prepare(store, doc)
    rev = store.history('u', 'ds', 'doc')[0]['revision']
    store.decide('u', 'ds', 'doc', rev, 'archive')
    store.include_existing('u')
    job, = prepare(store, doc)
    assert job['legacy']
    assert not store.resolve('u', 'ds', job, 'update', 'Drop constraint', [0], 102)
    assert store.resolve('u', 'ds', job, 'update', 'Keep constraint', [1], 102)
    doc = record('new')
    job, = prepare(store, doc)
    assert not job['legacy']
    assert store.resolve('u', 'ds', job, 'delete', 'Potential duplicate', [], 102)
    assert not store.authorized('u', 'ds', job, doc)
    job, = prepare(store, doc, WEEK + 102)
    assert job['deadline'] == WEEK + 102
    assert store.resolve('u', 'ds', job, 'restore', 'Evidence still applies', [], WEEK + 102)
    assert not prepare(store, doc)


def test_update_from_a_legacy_archive_survives_the_next_scan(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    prepare(store, doc)
    with store.db() as db:
        row = store._current(db, 'u', 'ds')['doc']
        legacy_signature = row['signature'].split('.')[0] + '.legacy'
        store._append(db, 'u', 'ds', 'doc', legacy_signature, 'archived', 'Manual review', '', 'archive')
    store.include_existing('u')
    job, = store.enqueue('u', 'ds', 'project', [doc], 100)
    assert store.resolve('u', 'ds', job, 'update', 'Obsolete fact', [1], 101)
    assert store.scan('u', 'ds', 'project', [doc])['counts'] == {'corrected': 1}
    doc['record']['references'] = ['different']
    assert store.scan('u', 'ds', 'project', [doc])['counts'] == {'active': 1}


@pytest.mark.parametrize('action', ['restore', 'keep'])
def test_legacy_lesson_is_not_charged_twice_after_rescan(tmp_path, monkeypatch, action):
    store = HealthStore(tmp_path / 'db')
    doc = dict(record(), lesson={'raw': 'Original lesson'}, attributable=False)
    store.scan('u', 'ds', 'project', [doc])
    with store.db() as db:
        row = store._current(db, 'u', 'ds')['doc']
        signature = row['signature'].split('.')[0] + '.legacy'
        store._append(db, 'u', 'ds', 'doc', signature, 'archived', 'Manual review', '', 'archive')
    store.include_existing('u')
    job, = store.enqueue('u', 'ds', 'project', [doc], 100)
    if action == 'keep':
        assert store.resolve('u', 'ds', job, 'ask', 'Check', [], 101)
        monkeypatch.setattr('memory.health.time.time', lambda: 102)
        store.decide('u', 'ds', 'doc', job['revision'], 'keep')
    else:
        assert store.resolve('u', 'ds', job, 'restore', 'Useful', [], 101)
    store.scan('u', 'ds', 'project', [doc])
    assert not store.enqueue('u', 'ds', 'project', [doc], 103)
    assert not store.queue_status('u', 'ds')
    doc['text'] = 'Changed lesson'
    store.scan('u', 'ds', 'project', [doc])
    assert store.enqueue('u', 'ds', 'project', [doc], 104)


def test_deadline_is_not_extended_by_rescan_and_model_can_choose_deletion(tmp_path):
    store = HealthStore(tmp_path / 'db')
    doc = record()
    job, = prepare(store, doc)
    assert store.resolve('u', 'ds', job, 'delete', 'No surviving detail', [], 110)
    assert not store.authorized('u', 'ds', job, doc)
    waiting, = prepare(store, doc, 120)
    assert waiting['deadline'] == 110 + WEEK
    with pytest.raises(ValueError):
        store.decide('u', 'ds', 'doc', waiting['revision'], 'undo')
    assert not store.resolve('u', 'ds', job, 'delete', 'Stale request', [], 110 + WEEK)
    assert store.resolve('u', 'ds', waiting, 'delete', 'Obsolete', [], 110 + WEEK)
    assert store.authorized('u', 'ds', waiting, doc)
    assert not store.authorized('u', 'ds', waiting, dict(doc, text='Replacement'))


def test_comparison_excludes_candidates_and_other_projects(tmp_path):
    store = HealthStore(tmp_path / 'db')
    source, pending, foreign = record('source'), record('pending'), record('other')
    foreign['record']['project'] = 'another'
    docs = [source, pending, foreign]
    store.scan('u', 'ds', 'project', docs, {'pending': 'a'})
    job, = store.enqueue('u', 'ds', 'project', docs, 200)
    assert job['doc']['id'] == 'pending'
    assert store.comparison('u', 'ds', 'project', docs) == [
        {'text': source['text'], 'date': source['record']['recorded_at']}]


def test_comparison_includes_old_project_sources_after_128_newer_notes(tmp_path):
    store = HealthStore(tmp_path / 'db')
    docs = [record(str(i)) for i in range(129)]
    docs[-1]['record']['recorded_at'] = '2024-01-01T00:00:00Z'
    docs[-1]['text'] = 'Fix: Unique old remedy'
    store.scan('u', 'ds', 'project', docs)
    assert store.comparison('u', 'ds', 'project', docs)[-1]['text'] == 'Fix: Unique old remedy'
