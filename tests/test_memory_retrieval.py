"""AX recall ranks project evidence without forwarding graph prompts."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from memory.retrieval import graph_sources, retrieve


def chunk(doc, text):
    return {'text': text, 'raw': {'id': 'chunk-' + doc, 'document_id': doc}}


def test_graph_references_use_only_local_sources_and_ignore_vendor_prompts():
    docs = {'a': chunk('a', 'local'), 'b': chunk('b', 'second')}
    evidence = [{'kind': 'graph_node', 'artifact_id': 'a', 'dataset_id': 'other'},
                {'kind': 'graph_node', 'artifact_id': 'b', 'dataset_id': 'ds'},
                {'kind': 'graph_edge', 'artifact_id': 'a', 'dataset_id': 'ds'},
                {'kind': 'segment', 'data_id': 'missing', 'dataset_id': 'ds'},
                {'kind': 'segment', 'data_id': 'a', 'dataset_id': 'ds'},
                {'kind': 'segment', 'data_id': 'b', 'dataset_id': 'ds'}]
    hits = [{'dataset_id': 'ds', 'text': 'forbidden prompt', 'metadata': {'evidence': evidence}}]
    assert graph_sources(hits, 'ds', docs) == [docs['b'], docs['a']]
    assert graph_sources(hits, 'other', docs) == []
    assert graph_sources([{'text': 'unattributed'}], 'ds', docs) == []


@pytest.mark.parametrize('mode', ['CHUNKS', 'GRAPH_COMPLETION', 'HYBRID'])
def test_modes_only_run_requested_searches_and_filter_before_ranking(mode):
    chunks = AsyncMock(return_value=[chunk('held', 'bad'), chunk('a', 'A'), chunk('b', 'B')])
    graph = AsyncMock(return_value=[chunk('held', 'bad'), chunk('b', 'B'), chunk('c', 'C')])
    result = asyncio.run(retrieve(mode, 2, chunks, graph, lambda hits: [h for h in hits if h['text'] != 'bad']))
    assert chunks.await_count == int(mode != 'GRAPH_COMPLETION')
    assert graph.await_count == int(mode != 'CHUNKS')
    assert result['mode'] == mode
    assert result['fallback'] is None
    assert [h['text'] for h in result['hits']] == {
        'CHUNKS': ['A', 'B'], 'GRAPH_COMPLETION': ['B', 'C'], 'HYBRID': ['B', 'A']}[mode]
    if mode == 'HYBRID':
        assert result['hits'][0]['retrieval'] == 'both'


def test_hybrid_survives_timeout_and_preserves_warming_status():
    graph = AsyncMock(side_effect=TimeoutError())
    chunks = AsyncMock(return_value=[chunk('a', 'A')])
    result = asyncio.run(retrieve('HYBRID', 3, chunks, graph, list))
    assert result['fallback'] == 'graph_timeout'
    assert result['hits'][0]['text'] == 'A'
    marker = {'source': 'system', 'status': 'memory_warming_up'}
    result = asyncio.run(retrieve('HYBRID', 3, AsyncMock(return_value=[marker]), AsyncMock(return_value=[]), list))
    assert result['hits'] == [marker]
    retry = retrieve('HYBRID', 3, AsyncMock(side_effect=ValueError()), graph, list)
    with pytest.raises(RuntimeError):
        asyncio.run(retry)


def test_hybrid_keeps_distinct_chunks_but_never_returns_same_text_twice():
    hits = [chunk('a', 'first'), chunk('b', 'first'), chunk('c', 'last')]
    result = asyncio.run(retrieve('HYBRID', 2, AsyncMock(return_value=hits), AsyncMock(return_value=[]), list))
    assert [h['text'] for h in result['hits']] == ['first', 'last']
    assert result['fallback'] == 'graph_empty'


def test_channel_counters_observe_degraded_hybrid_before_merge():
    from memory.quality_metrics import MemoryMetrics

    metrics = MemoryMetrics()
    result = asyncio.run(retrieve('HYBRID', 3, AsyncMock(side_effect=RuntimeError('sensitive')),
                                  AsyncMock(return_value=[chunk('a', 'allowed')]), list, observe=metrics.channel))
    assert result['fallback'] == 'chunks_error'
    assert result['hits'][0]['retrieval'] == 'graph'
    report = metrics.render()
    assert 'popot_memory_channel_nonempty_total{channel="graph"} 1\n' in report
    assert 'popot_memory_channel_errors_total{channel="chunks"} 1\n' in report
    assert 'sensitive' not in report


def test_rank_feedback_is_scoped_reversible_and_never_admits_held_sources(tmp_path):
    from memory.health import HealthStore

    path = tmp_path / 'votes.db'
    store = HealthStore(path)
    hits = [chunk('a', 'First'), chunk('b', 'Fix: second'), chunk('c', 'Third')]
    docs = [{'text': h['text'], 'id': h['raw']['document_id'], 'record': {}} for h in hits]
    store.scan('user', 'ds', 'project', docs)

    def ranking(owner='user', dataset='ds'):
        result = asyncio.run(retrieve('HYBRID', 2, AsyncMock(return_value=hits), AsyncMock(return_value=[]),
                                     lambda rows: store.filter(owner, dataset, rows),
                                     weights=store.weights(owner, dataset)))
        return [r['text'] for r in result['hits']]

    info = {'with_memory': 2, 'results': [{'decision': 'selected', 'text': 'First', 'chars': 5}]}
    for _ in range(2):
        store.observe_turn('user', 'ds', 'turn', info, 'blocked')
    assert ranking() == ['First', 'Fix: second']
    for _ in range(2):
        store.rate('user', 'ds', 'turn', 'First', 'unhelpful')
    assert HealthStore(path).ratings('user', 'ds', 'turn', ['First']) == {
        'First': {'helpful': 0, 'unhelpful': 1, 'vote': 'unhelpful', 'outcomes': {'blocked': 1}}}
    assert ranking()[0] == 'Fix: second'
    assert ranking('other')[0] == ranking(dataset='other')[0] == 'First'
    store.rate('user', 'ds', 'turn', 'First', 'clear')
    assert ranking()[0] == 'First'
    store.rate('user', 'ds', 'turn', 'Fix: second', 'helpful')
    assert ranking()[0] == 'Fix: second'
    store.rate('user', 'ds', 'turn', 'Fix: second', 'unhelpful')
    assert ranking() == ['First', 'Third']
    store.rate('user', 'ds', 'turn', 'Fix: second', 'helpful')
    store.decide('user', 'ds', 'b', store.history('user', 'ds', 'b')[0]['revision'], 'hold')
    assert ranking() == ['First', 'Third']
    assert 'Fix: second' not in store.metrics('user')
    assert 'popot_memory_ratings{vote="helpful"} 1' in store.metrics('user')


def test_only_full_selected_passages_sent_to_a_model_allow_review():
    from memory.health import reviewable

    hit = {'text': 'hello', 'chars': 5, 'decision': 'selected', 'id': 'abc', 'rank': 1}
    info = {'results': [hit, {**hit, 'decision': 'duplicate'}, {**hit, 'chars': 10}], 'with_memory': 1}
    assert reviewable(info) == [hit]
    assert not reviewable({**info, 'with_memory': 0})
    assert not reviewable(None)


def test_multilingual_runs_after_quarantine_and_failure_preserves_fusion():
    hits = [chunk('a', 'one'), chunk('b', 'two'), chunk('c', 'held')]
    rerank = AsyncMock(return_value=['two', 'one'])
    def search():
        return asyncio.run(retrieve('HYBRID', 1, AsyncMock(return_value=hits), AsyncMock(return_value=[]),
                                    lambda rows: rows[:2], rerank=rerank))
    assert search()['hits'][0]['text'] == 'two'
    rerank.assert_awaited_once_with(['one', 'two'])
    rerank.side_effect = TimeoutError()
    assert search()['hits'][0]['text'] == 'one'


def test_approved_fact_is_prioritized_within_relevant_results(tmp_path):
    from memory.health import HealthStore

    store = HealthStore(tmp_path / 'ledger')
    docs = [{'id': 'a', 'text': 'AUDIT_MODE=fast', 'record': {}},
            {'id': 'b', 'text': 'AUDIT_MODE=slow', 'record': {}}]
    report = store.scan('u', 'ds', 'app', docs)
    store.decide('u', 'ds', 'b', report['items'][1]['revision'], 'verify')
    hits = [chunk('x', 'summary'), chunk('b', docs[1]['text'])]
    result = asyncio.run(retrieve('CHUNKS', 1, AsyncMock(return_value=hits), None, list,
                                  weights=store.weights('u', 'ds')))
    assert result['hits'][0]['text'] == 'AUDIT_MODE=slow'


@pytest.mark.parametrize(('stored', 'status'), [('fast', 'verified'), ('slow', 'corrected')])
def test_unhelpful_vote_overrides_source_boost_until_cleared(tmp_path, stored, status):
    from memory.health import HealthStore, _digest

    store = HealthStore(tmp_path / 'ledger', local_projects=['app'])
    doc = {'id': 'a', 'text': f'Fact: AUDIT_MODE={stored}', 'record': {'references': ['config.env']}}
    report = store.scan('u', 'ds', 'app', [doc], sources={'config.env': {'AUDIT_MODE': 'fast'}})
    assert report['counts'] == {status: 1}
    text = 'Fact: AUDIT_MODE=fast'
    key = _digest(text)
    assert store.weights('u', 'ds')[key] == 1.6
    store.rate('u', 'ds', 'turn', text, 'unhelpful')
    assert store.weights('u', 'ds')[key] < 1
    store.rate('u', 'ds', 'turn', text, 'clear')
    assert store.weights('u', 'ds')[key] == 1.6


def test_lexical_recovers_after_outages_and_uses_same_filter_and_deduplication():
    lexical = AsyncMock(return_value=[chunk('held', 'bad'), chunk('1','good'), chunk('2','good')])
    failing = AsyncMock(side_effect=TimeoutError())
    result = asyncio.run(retrieve('HYBRID', 3, failing, failing,
                                 lambda hits: [h for h in hits if h['text'] != 'bad'], lexical=lexical))
    assert [(h['text'],h['retrieval']) for h in result['hits']] == [('good','lexical')]
    result = asyncio.run(retrieve('HYBRID', 1, AsyncMock(return_value=[chunk('a','s'),chunk('b','good')]),
                                  AsyncMock(return_value=[]), list,
                                  lexical=AsyncMock(return_value=[chunk('b','good')])))
    assert result['hits'][0]['text'] == 'good'
    assert result['hits'][0]['retrieval'] == 'chunks+lexical'


def test_action_matches_give_a_small_bounded_boost_without_inventing_votes(tmp_path):
    from memory.health import HealthStore, _digest
    store = HealthStore(tmp_path / 'ledger')
    info = {'with_memory': 1, 'results': [{'decision':'selected', 'text':'hint', 'chars':4,
                                         'action_match':'read_file'}]}
    for turn in range(10):
        store.observe_turn('u', 'ds', str(turn), info, 'completed')
    assert 1 < store.weights('u', 'ds')[_digest('hint')] <= 1.15
    assert not store.weights('u', 'other')
    store.rate('u', 'ds', '1', 'hint', 'unhelpful')
    assert store.weights('u', 'ds')[_digest('hint')] < 1


def test_old_matches_expire_but_manual_feedback_survives(tmp_path, monkeypatch):
    from memory.health import HealthStore, _digest
    store = HealthStore(tmp_path / 'ledger')
    info = {'with_memory': 1, 'results': [{'decision':'selected', 'text':'hint', 'chars':4,
                                         'action_match':'run_checks'}]}
    monkeypatch.setattr('memory.health.time.time', lambda: 100)
    store.observe_turn('u', 'ds', 'blocked', info, 'blocked')
    assert _digest('hint') not in store.weights('u', 'ds')
    store.observe_turn('u', 'ds', 'first', info, 'completed')
    assert store.weights('u', 'ds')[_digest('hint')] > 1
    store.rate('u', 'ds', 'first', 'manual', 'helpful')
    monkeypatch.setattr('memory.health.time.time', lambda: 100 + 31 * 86400)
    weights = store.weights('u', 'ds')
    assert _digest('hint') not in weights
    assert weights[_digest('manual')] > 1


def test_context_weights_respect_role_time_and_shared_rules():
    from datetime import datetime, timezone

    from memory.retrieval import context_factor

    time = datetime(2026, 6, 8, tzinfo=timezone.utc)
    record = {'agent_role':'designer','recorded_at':'2026-06-07T04:30:00Z','memories':[{'kind':'fix'}]}
    assert context_factor(record, 'designer', 'restore image', time) > context_factor(record, 'writer', 'restore image', time)
    assert context_factor(record, 'writer', 'за последние 3 дня', time) > 1
    assert context_factor(record, 'writer', '2026-06-07', time) > 1
    assert context_factor(record, 'writer', 'yesterday', time) > 1
    assert context_factor(record, 'writer', 'today', time) < 1
    assert context_factor({'recorded_at':'invalid'}, 'writer', 'today', time) == 1
    record['memories'] = [{'kind':'rule'}]
    assert context_factor(record, 'writer', 'edit', time) == context_factor(record, 'designer', 'edit', time)


def test_index_reorders_only_eligible_results_and_outages_leave_fusion_intact():
    hits = [chunk('a', 'one'), chunk('b', 'two'), chunk('c', 'held')]
    adjust = AsyncMock(return_value={'two': 2, 'held': 10})

    def search():
        return asyncio.run(retrieve('HYBRID', 1, AsyncMock(return_value=hits), AsyncMock(return_value=[]),
                                    lambda rows: rows[:2], adjust=adjust))['hits'][0]['text']

    assert search() == 'two'
    assert set(adjust.await_args.args[0]) == {'one', 'two'}
    adjust.side_effect = TimeoutError()
    assert search() == 'one'


def test_archived_prefix_does_not_consume_the_candidate_window(tmp_path):
    from memory.health import HealthStore

    store = HealthStore(tmp_path / 'ledger')
    docs = [{'id': key, 'text': key, 'record': {}} for key in ('old', 'a', 'b')]
    store.scan('user', 'ds', 'app', docs)
    store.decide('user', 'ds', 'old', store.history('user', 'ds', 'old')[0]['revision'], 'archive')
    hits = [chunk('old', str(i)) for i in range(25)] + [chunk('a', 'one'), chunk('b', 'two')]

    async def fetch(top_k=14):
        return hits[:top_k]

    result = asyncio.run(retrieve('CHUNKS', 2, fetch, None, lambda h: store.filter('user', 'ds', h)))
    assert [h['text'] for h in result['hits']] == ['one', 'two']


def test_hybrid_finds_exact_pull_request_in_local_metadata_even_outside_bm25():
    url = 'https://github.com/Team/App/pull/101'

    def source(doc, ref):
        hit = chunk(doc, doc)
        hit['raw']['external_metadata'] = {'popot_memory': {'record': {'references': [ref]}}}
        return hit

    docs = [source('foreign', url.replace('App', 'Other')), source('near', url + '1'),
            source('archived', url), source('match', url.lower())]
    generic = [chunk('other', 'general advice')]
    result = asyncio.run(retrieve('HYBRID', 2, AsyncMock(return_value=generic),
        AsyncMock(return_value=[]), lambda hits: [h for h in hits if h['text'] != 'archived'],
        lexical=AsyncMock(return_value=[]), reference=(f'Проверь {url}/files', docs)))
    assert [h['text'] for h in result['hits']] == ['match', 'general advice']


def test_graph_replenishes_filtered_evidence_even_when_edges_share_documents():
    async def graph(top_k=13):
        hits = [chunk('old', 'archived')]
        if top_k >= 200:
            hits.append(chunk('a', 'active'))
        return hits

    result = asyncio.run(retrieve('GRAPH_COMPLETION', 1, None, graph,
                                 lambda hits: [h for h in hits if h['text'] != 'archived'], held=119))
    assert [h['text'] for h in result['hits']] == ['active']


def test_expansion_is_bounded_and_timeout_keeps_eligible_passages():
    hits = [chunk('a', 'first')] + [chunk('held', 'old')] * 300

    def allowed(rows):
        return [r for r in rows if r['text'] != 'old']

    async def timeout_on_expansion(top_k):
        if top_k > 14:
            raise TimeoutError
        return hits[:top_k]

    result = asyncio.run(retrieve('CHUNKS', 2, timeout_on_expansion, None, allowed))
    assert [h['text'] for h in result['hits']] == ['first']
    fetch = AsyncMock(side_effect=lambda size: hits[:size])
    result = asyncio.run(retrieve('CHUNKS', 2, fetch, None, allowed, held=1000))
    assert [h['text'] for h in result['hits']] == ['first']
    fetch.assert_awaited_once_with(256)


def test_duplicate_text_cannot_crowd_out_distinct_passages():
    hits = [chunk(str(i), 'repeated') for i in range(20)] + [chunk('last', 'distinct')]
    fetch = AsyncMock(side_effect=lambda size: hits[:size])
    result = asyncio.run(retrieve('CHUNKS', 2, fetch, None, list))
    assert [h['text'] for h in result['hits']] == ['repeated', 'distinct']


def test_hybrid_combines_overlapping_statements_only_within_the_same_scope():
    def source(key, detail, ref='pr1'):
        hit = chunk(key, 'Rule: Shared rule\n\nFix: ' + detail)
        record = {'project': 'p', 'references': [ref], 'memories': [
            {'kind': 'rule', 'text': 'Shared rule'}, {'kind': 'fix', 'text': detail}]}
        hit['raw']['external_metadata'] = {'popot_memory': {'record': record}}
        return hit

    docs = [source('a', 'First'), source('b', 'Second'), source('c', 'Other', 'pr2')]
    result = asyncio.run(retrieve('HYBRID', 2, AsyncMock(return_value=docs), AsyncMock(return_value=[]),
                                  list, reference=('query', docs)))
    merged, separate = result['hits']
    assert merged['text'] == 'Rule: Shared rule\n\nFix: First\n\nFix: Second'
    assert separate['text'] == docs[2]['text']
    record = merged['raw']['external_metadata']['popot_memory']['record']
    assert [s['document'] for s in record['sources']] == ['a', 'b']
    assert [s['statements'] for s in record['sources']] == [[0, 1], [0, 2]]
    assert 'Second' not in str(docs[0])


def test_graph_replenishes_after_multiple_edges_resolve_to_one_active_document():
    docs = {key: chunk(key, key) for key in ('a', 'b')}
    refs = [{'dataset_id': 'ds', 'kind': 'segment', 'data_id': key} for key in ['a'] * 14 + ['b']]

    async def graph(top_k):
        hits = [{'dataset_id': 'ds', 'metadata': {'evidence': refs[:top_k]}}]
        return graph_sources(hits, 'ds', docs, distinct=False)

    result = asyncio.run(retrieve('GRAPH_COMPLETION', 2, None, graph, list))
    assert [h['text'] for h in result['hits']] == ['a', 'b']


def test_exact_references_are_ranked_before_limit():
    url = 'https://github.com/team/app/pull/12'
    docs = [chunk(key, key) for key in ('a', 'b')]
    for hit in docs:
        hit['raw']['external_metadata'] = {'popot_memory': {'record': {'references': [url]}}}
    for limit in (1, 2):
        result = asyncio.run(retrieve('HYBRID', limit, AsyncMock(return_value=[docs[1]]),
            AsyncMock(return_value=[]), list, lexical=AsyncMock(return_value=[]), reference=(url, docs)))
        assert result['hits'][0]['text'] == 'b'


def test_expand_graph_after_unmapped_evidence():
    docs = {'a': chunk('a', 'a')}
    refs = [{'dataset_id': 'ds', 'kind': 'segment', 'data_id': key} for key in ['unknown'] * 18 + ['a']]

    async def graph(top_k):
        hits = [{'dataset_id': 'ds', 'metadata': {'evidence': refs[:top_k]}}]
        return graph_sources(hits, 'ds', docs, distinct=False)

    result = asyncio.run(retrieve('GRAPH_COMPLETION', 1, None, graph, list))
    assert [h['text'] for h in result['hits']] == ['a']


def test_retrieval_skips_unusable_hits_and_missing_reference(monkeypatch):
    from memory import retrieval

    assert retrieval._distinct([{'status': 'other'}, {'text': ' kept '}]) == [{'text': ' kept '}]

    async def run():
        chunks = AsyncMock(return_value=[{'text': 'A', 'source': 'chunks'}])
        graph = AsyncMock(return_value=[])
        lexical = AsyncMock(return_value=[])
        monkeypatch.setattr(retrieval, '_reference_hits',
                            lambda query, sources: [{'text': 'missing', 'source': 'system'}])
        return await retrieval.retrieve('HYBRID', 3, chunks, graph, lambda rows: rows,
                                        lexical=lexical, reference=('query', ('src',)))

    result = asyncio.run(run())
    assert [hit['text'] for hit in result['hits']] == ['A']
