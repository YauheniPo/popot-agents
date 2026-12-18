"""Coverage for graph-index factors used to adjust hybrid retrieval."""
import asyncio
import importlib.util
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest


def _module(name, **attrs):
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    return module


@asynccontextmanager
async def _context(*_args, **_kwargs):
    yield None


def _load_index_weights(search, centroids, graph_states):
    class CollectionNotFoundError(Exception):
        pass

    vector = SimpleNamespace(search=search)
    graph = SimpleNamespace(get_node_truth_state=AsyncMock(return_value=graph_states))
    align = SimpleNamespace(query_coords=Mock(return_value=[1.0, 2.0]),
                            truth_factor=Mock(return_value=2.0))
    buckets = {'x': object()}

    def bucket_id(scope, document_id):
        return 'x' if document_id == 'd1' else 'none'

    gateway = Mock()
    gateway.return_value.embed_text = AsyncMock(return_value=[[0.1, 0.2]])
    stubs = {
        'cognee': _module('cognee'),
        'cognee.context_global_variables': _module(
            'cognee.context_global_variables', set_database_global_context_variables=_context),
        'cognee.infrastructure': _module('cognee.infrastructure'),
        'cognee.infrastructure.databases': _module('cognee.infrastructure.databases'),
        'cognee.infrastructure.databases.graph': _module(
            'cognee.infrastructure.databases.graph', get_graph_engine=AsyncMock(return_value=graph)),
        'cognee.infrastructure.databases.vector': _module(
            'cognee.infrastructure.databases.vector', get_vector_engine_async=AsyncMock(return_value=vector)),
        'cognee.infrastructure.databases.vector.embeddings': _module(
            'cognee.infrastructure.databases.vector.embeddings'),
        'cognee.infrastructure.databases.vector.embeddings.EmbeddingGateway': _module(
            'cognee.infrastructure.databases.vector.embeddings.EmbeddingGateway', EmbeddingGateway=gateway),
        'cognee.infrastructure.databases.vector.embeddings.get_embedding_engine': _module(
            'cognee.infrastructure.databases.vector.embeddings.get_embedding_engine',
            get_embedding_engine=Mock(return_value=object())),
        'cognee.infrastructure.databases.vector.exceptions': _module(
            'cognee.infrastructure.databases.vector.exceptions',
            CollectionNotFoundError=CollectionNotFoundError),
        'cognee.modules': _module('cognee.modules'),
        'cognee.modules.retrieval': _module('cognee.modules.retrieval'),
        'cognee.modules.retrieval.utils': _module('cognee.modules.retrieval.utils'),
        'cognee.modules.retrieval.utils.global_context': _module(
            'cognee.modules.retrieval.utils.global_context',
            GLOBAL_CONTEXT_SUMMARY_COLLECTION='summary'),
        'cognee.modules.truth_subspace': _module('cognee.modules.truth_subspace', align=align),
        'cognee.modules.truth_subspace.centroids': _module(
            'cognee.modules.truth_subspace.centroids', load_centroids=centroids, pad_coords=lambda c: c),
        'cognee.tasks': _module('cognee.tasks'),
        'cognee.tasks.memify': _module('cognee.tasks.memify'),
        'cognee.tasks.memify.global_context_index': _module(
            'cognee.tasks.memify.global_context_index'),
        'cognee.tasks.memify.global_context_index.ids': _module(
            'cognee.tasks.memify.global_context_index.ids', create_document_bucket_id=bucket_id),
    }
    path = Path(__file__).resolve().parents[1] / 'memory' / 'index_weights.py'
    spec = importlib.util.spec_from_file_location('_index_weights_pr102', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
        module.align = align
        module.CollectionNotFoundError = CollectionNotFoundError
    return module, vector, align, buckets


def test_index_factors_full_path_and_branch_edges():
    bucket = SimpleNamespace(id='x')
    search = AsyncMock(return_value=[bucket])
    centroids = AsyncMock(return_value=[SimpleNamespace(truth_epoch=3, centroid=[0.0, 1.0])])
    graph_states = {'n1': {'truth_epoch': 3, 'truth_alignment': [{'x': 1}]},
                    'n2': {'truth_epoch': 2}}
    module, vector, align, _ = _load_index_weights(search, centroids, graph_states)
    dataset = SimpleNamespace(id='dataset-1', owner_id='owner-1')
    candidates = {
        'a': {'raw': {'id': 'n1', 'document_id': 'd1'}},
        'b': {'raw': {'id': 'n2', 'document_id': 'd2'}},
        'c': {'raw': None},
    }
    factors = asyncio.run(module.index_factors(dataset, 'query', candidates))
    assert factors == {'a': pytest.approx(2.3)}
    search.assert_awaited_once()
    assert search.call_args.args[:2] == ('summary', None)
    assert align.truth_factor.call_count == 1


def test_index_factors_missing_centroids_and_collection_errors():
    dataset = SimpleNamespace(id='dataset-1', owner_id='owner-1')
    candidates = {'a': {'raw': {'id': 'n1', 'document_id': 'd1'}}}

    # No centroids stored yet.
    module, _, _, _ = _load_index_weights(
        AsyncMock(return_value=[SimpleNamespace(id='x')]), AsyncMock(return_value=[]), {})
    assert asyncio.run(module.index_factors(dataset, 'query', candidates)) == {'a': pytest.approx(1.15)}

    # Bucket collection is absent.
    module2, vector2, _, _ = _load_index_weights(AsyncMock(), AsyncMock(return_value=[]), {})
    vector2.search = AsyncMock(side_effect=module2.CollectionNotFoundError())
    assert asyncio.run(module2.index_factors(dataset, 'query', candidates)) == {}

    # Centroids collection is absent.
    module3, _, _, _ = _load_index_weights(
        AsyncMock(return_value=[SimpleNamespace(id='x')]), AsyncMock(), {})
    module3.load_centroids = AsyncMock(side_effect=module3.CollectionNotFoundError())
    assert asyncio.run(module3.index_factors(dataset, 'query', candidates)) == {'a': pytest.approx(1.15)}
