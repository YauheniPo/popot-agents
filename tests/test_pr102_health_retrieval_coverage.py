"""Coverage for memory health decisions and retrieval reranking paths."""
import asyncio
import os
import sys
import time
import types
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from memory import health, retrieval


def test_health_verified_python_and_assignment_branches(tmp_path):
    assert health._verified({'text': 'Fact: something else', 'record': {'references': ['src']}}, {}) is None
    assert health._verified(
        {'text': 'Fact: Python 3.12 is used in CI.', 'record': {'references': ['src']}},
        {'src': {}}) is None
    assert health._verified(
        {'text': 'Fact: PYTHON_VERSION=3.12', 'record': {'references': ['src']}},
        {'src': {'PYTHON_VERSION': '3.12'}}) == ('verified', 'src', '')
    with pytest.raises(ValueError):
        health.HealthStore(tmp_path / 'bad.db', local_projects='not-a-list')


def test_health_decisions_rating_pending_and_budget(tmp_path):
    store = health.HealthStore(tmp_path / 'health.db')
    store.scan('owner', 'dataset', 'project', [
        {'id': 'doc-1', 'text': 'Fact: stable', 'record': {
            'recorded_at': '2020-01-01T00:00:00Z', 'memories': []}}])
    with store.db() as db:
        revision = db.execute(
            "SELECT revision FROM current WHERE owner=? AND dataset=? AND document=?",
            ('owner', 'dataset', 'doc-1')).fetchone()[0]
    with pytest.raises(ValueError, match='No previous decision'):
        store.decide('owner', 'dataset', 'doc-1', revision, 'undo')
    with pytest.raises(ValueError, match='Unknown action'):
        store.decide('owner', 'dataset', 'doc-1', revision, 'bogus')
    with pytest.raises(ValueError, match='Unknown rating'):
        store.rate('owner', 'dataset', 'turn', 'text', 'bogus')
    assert store.budget_available(time.time()) is True
    assert health.HealthStore(tmp_path / 'empty.db').pending('owner', 'dataset', False) is None


def test_multilingual_ranker_load_rank_and_context_factor(monkeypatch):
    class Vector:
        def __init__(self, value):
            self.value = value

        def __matmul__(self, other):
            return self.value * other.value

    class Model:
        def embed(self, inputs, batch_size=8):
            assert batch_size == 8
            return [Vector(1), Vector(2), Vector(3)]

    loaded = {}
    fastembed = types.ModuleType('fastembed')

    def text_embedding(model, **kwargs):
        loaded.update(model=model, **kwargs)
        return Model()

    fastembed.TextEmbedding = text_embedding
    monkeypatch.setenv('AX_MULTILINGUAL_MODEL', 'model-name')
    monkeypatch.setenv('FASTEMBED_CACHE_PATH', '/tmp/cache')
    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    with patch.dict(sys.modules, {'fastembed': fastembed}):
        ranker = retrieval.MultilingualRanker()
        ranker.load()
    assert ranker.model is not None
    assert loaded == {'model': 'model-name', 'threads': 2, 'cache_dir': '/tmp/cache', 'local_files_only': True}

    unavailable = retrieval.MultilingualRanker()
    with pytest.raises(RuntimeError):
        unavailable.rank('query', ['a'])
    assert ranker.rank('query', ['a', 'b']) == ['b', 'a']
    assert not ranker.lock.locked()

    naive = retrieval.context_factor(
        {'recorded_at': '2026-01-01T00:00:00', 'memories': []}, None, '2026-01-01',
        datetime.now(timezone.utc))
    assert naive == 1


def test_retrieve_hybrid_channels_observers_and_empty_fallback():
    async def alpha(_window):
        return [{'text': 'alpha'}]

    async def empty(_window):
        return []

    async def system_only(_window):
        return [{'source': 'system', 'status': 'other', 'text': 'x'}]

    result = asyncio.run(retrieval.retrieve(
        'HYBRID', 5, alpha, alpha, lambda hits: hits, lexical=alpha))
    assert result['hits'][0]['retrieval'] == 'all'

    observed = []

    async def two(_window):
        return [{'text': 'alpha'}, {'text': 'beta'}]

    async def adjust(candidates):
        return {'alpha': 2.0, 'beta': 1.0}

    async def rerank(texts):
        return list(reversed(texts))

    result = asyncio.run(retrieval.retrieve(
        'CHUNKS', 5, two, empty, lambda hits: hits,
        observe=lambda *args: observed.append(args), adjust=adjust, rerank=rerank))
    assert {entry[0] for entry in observed} >= {'chunks', 'index', 'multilingual'}
    assert len(result['hits']) == 2

    result = asyncio.run(retrieval.retrieve(
        'HYBRID', 5, empty, empty, lambda hits: hits))
    assert result == {'mode': 'HYBRID', 'fallback': None, 'hits': []}

    result = asyncio.run(retrieval.retrieve(
        'CHUNKS', 5, system_only, empty, lambda hits: hits))
    assert result['hits'] == []
