"""Coverage for PR-103 memory health review, batching and archived routes."""
import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest

from tests import test_health_api_coverage
from tests.test_health_api_coverage import HTTPException, _fake_app


health_api = test_health_api_coverage.health_api


def test_health_api_scan_dataset_curates_batches(health_api):
    module, deps = health_api
    user = SimpleNamespace(id='owner')
    dataset = SimpleNamespace(id='ds-id', name='project')
    deps.get_dataset_data.return_value = []
    deps.list_conflicts.return_value = []
    module.store = SimpleNamespace(local_projects=[], enqueue=Mock(return_value=[]), scan=Mock(return_value={'counts': {}}),
                                   curate=Mock(side_effect=[{'doc': 'batch'}, None]))
    batches = {}
    asyncio.run(module.scan_dataset(user, dataset, batches=batches))
    assert batches == {'ds-id': {'doc': 'batch'}}
    asyncio.run(module.scan_dataset(user, dataset, batches=batches))
    assert batches == {'ds-id': {'doc': 'batch'}}


def test_health_api_review_memory_and_archived_route(health_api):
    module, deps = health_api
    batch = {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}}
    module.store = SimpleNamespace(reserve_memory_call=Mock(return_value=False),
                                   apply_review=Mock(return_value=2))
    deferred = module.stats['deferred']
    gateway = SimpleNamespace(acreate_structured_output=AsyncMock(
        return_value={'pairs': [{'redundant': 'doc', 'retained': 'doc2'}]}))
    cognee = ModuleType('cognee')
    cognee.__path__ = []
    infrastructure = ModuleType('cognee.infrastructure')
    infrastructure.__path__ = []
    llm = ModuleType('cognee.infrastructure.llm')
    llm.__path__ = []
    packages = {'cognee': cognee, 'cognee.infrastructure': infrastructure,
                'cognee.infrastructure.llm': llm}
    gateway_module = ModuleType('cognee.infrastructure.llm.LLMGateway')
    gateway_module.LLMGateway = gateway
    packages['cognee.infrastructure.llm.LLMGateway'] = gateway_module
    with patch.dict(sys.modules, packages):
        asyncio.run(module.review_memory('owner', 'ds', batch))
        assert module.stats['deferred'] == deferred + 1
        module.store.reserve_memory_call.return_value = True
        asyncio.run(module.review_memory('owner', 'ds', batch))
    module.store.apply_review.assert_called_once_with('owner', 'ds', batch, [('doc', 'doc2')])

    app = _fake_app()
    module.install(app)
    archived = app.routes['get', '/api/v1/popot/memory-health/{dataset}/archived']
    dataset = UUID('12345678-1234-5678-1234-567812345678')
    user = SimpleNamespace(id='owner')
    deps.session._local_dashboard.return_value = False
    coroutine = archived(dataset, None, user=user)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coroutine)
    assert (caught.value.status_code, caught.value.detail) == (404, module.DASHBOARD_ONLY)
    deps.session._local_dashboard.return_value = True
    deps.get_datasets.return_value = []
    coroutine = archived(dataset, None, user=user)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(coroutine)
    assert caught.value.status_code == 404
    deps.get_datasets.return_value = [SimpleNamespace(id=dataset)]
    module.store = SimpleNamespace(archived=Mock(return_value=['a', 'b']))
    response = asyncio.run(archived(dataset, None, user=user))
    assert response.content == ['a', 'b']
    assert response.headers == {'Cache-Control': 'no-store'}


def test_health_api_scheduled_scan_reviews_curated_batch(health_api, monkeypatch):
    module, deps = health_api
    key = '12345678-1234-5678-1234-567812345678'
    report = {'dataset': key, 'items': [], 'counts': {'active': 1}}

    async def scan_all(user, *, batches=None):
        batches[key] = {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}}
        return [report]

    module.get_default_user = AsyncMock(return_value=SimpleNamespace(id='owner'))
    module.scan_all = scan_all
    module.refresh_indexes = AsyncMock()
    module.review_memory = AsyncMock()
    improve = AsyncMock(return_value=SimpleNamespace(stage=lambda name: None))
    monkeypatch.setattr(sys.modules["cognee.api.v1.improve"], "improve", improve)
    module.store = SimpleNamespace(pending=Mock(return_value='v1'),
                                   budget_available=Mock(return_value=True),
                                   finish=Mock())
    monkeypatch.setenv('IMPROVE_AUTO_ENABLED', 'true')
    monkeypatch.setenv('LLM_API_KEY', 'key')
    monkeypatch.setenv('IMPROVE_REVIEW_CONFLICTS', 'true')
    asyncio.run(module.scheduled_scan())
    improve.assert_awaited_once()
    module.review_memory.assert_awaited_once_with(
        'owner', key, {'doc': {'text': 'Fact', 'date': '2026-01-01', 'scope': 'project'}})
