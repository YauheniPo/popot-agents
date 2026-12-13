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
    with pytest.raises(RuntimeError):
        asyncio.run(retrieve('HYBRID', 3, AsyncMock(side_effect=ValueError()), graph, list))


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
