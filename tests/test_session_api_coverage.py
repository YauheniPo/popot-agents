"""Coverage for authenticated session lifecycle and dashboard routes."""
import asyncio
import importlib.util
import json
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _module(name, **attrs):
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    return module


@asynccontextmanager
async def _async_context(value):
    yield value


def _session_env():
    class App:
        def __init__(self):
            self.routes = {}
        def post(self, path):
            def register(handler):
                self.routes['post', path] = handler
                return handler
            return register
        def get(self, path):
            def register(handler):
                self.routes['get', path] = handler
                return handler
            return register

    app = App()
    manager = SimpleNamespace(add_agent_trace_step=AsyncMock(), is_auto_feedback_enabled=Mock(return_value=True))
    deps = SimpleNamespace(
        app=app, manager=manager,
        get_datasets_by_name=AsyncMock(return_value=[SimpleNamespace(id='ds-id')]),
        create_authorized_dataset=AsyncMock(return_value=SimpleNamespace(id='ds-id')),
        ensure_and_touch_session=AsyncMock(), accumulate_usage=AsyncMock(),
        get_session_row=AsyncMock(return_value=None), mark_ended=AsyncMock(),
        provider_diagnostics=Mock(return_value={'trace': None}),
        cache=SimpleNamespace(get_value=AsyncMock(return_value=None), set_value=AsyncMock()),
        feedback_status=AsyncMock(return_value=None),
        schedule_feedback=AsyncMock(),
        metrics=SimpleNamespace(agent=Mock(), turn=Mock(), render=Mock(return_value='metrics\n')),
        health_metrics=Mock(return_value='health_metrics\n'),
        observe_turn=Mock(), rate=Mock(), ratings=Mock(return_value={}), reviewable=Mock(return_value=[]),
        content_hash_predicates=Mock(return_value=[]),
        is_data_item_completed=Mock(return_value=True),
        relational_engine=SimpleNamespace(get_async_session=Mock(return_value=_async_context(None))),
        Data=type('Data', (), {'id': object(), 'external_metadata': object(), 'pipeline_status': object()}),
        Dataset=type('Dataset', (), {'name': object(), 'id': object(), 'owner_id': object()}),
    )
    fastapi = _module('fastapi', Depends=lambda dependency: dependency, HTTPException=HTTPException,
                      BackgroundTasks=object)
    feedback = _module('feedback', feedback_status=deps.feedback_status,
                       metrics=deps.metrics, schedule_feedback=deps.schedule_feedback)
    provider_diag = _module('provider_diagnostics',
                            provider_diagnostics=deps.provider_diagnostics)
    health = _module('health', reviewable=deps.reviewable)
    health_api = _module('health_api', health_metrics=deps.health_metrics,
                         store=SimpleNamespace(observe_turn=deps.observe_turn, rate=deps.rate,
                                               ratings=deps.ratings))
    cache_mod = _module('cognee.infrastructure.databases.cache.get_cache_engine',
                        get_cache_engine=Mock(return_value=deps.cache))
    relational = _module('cognee.infrastructure.databases.relational',
                         get_relational_engine=Mock(return_value=deps.relational_engine))
    sqlalchemy = _module('sqlalchemy', select=Mock(side_effect=lambda *a: SimpleNamespace(
        where=Mock(return_value='statement'))))
    stubs = {
        'fastapi': fastapi, 'feedback': feedback, 'provider_diagnostics': provider_diag,
        'health': health, 'health_api': health_api, 'sqlalchemy': sqlalchemy,
        'cognee': _module('cognee'), 'cognee.api': _module('cognee.api'),
        'cognee.api.client': _module('cognee.api.client', app=app),
        'cognee.infrastructure': _module('cognee.infrastructure'),
        'cognee.infrastructure.session': _module('cognee.infrastructure.session'),
        'cognee.infrastructure.session.get_session_manager': _module(
            'cognee.infrastructure.session.get_session_manager',
            get_session_manager=Mock(return_value=manager)),
        'cognee.infrastructure.databases': _module('cognee.infrastructure.databases'),
        'cognee.infrastructure.databases.cache': _module('cognee.infrastructure.databases.cache'),
        'cognee.infrastructure.databases.cache.get_cache_engine': cache_mod,
        'cognee.infrastructure.databases.relational': relational,
        'cognee.modules': _module('cognee.modules'),
        'cognee.modules.data': _module('cognee.modules.data'),
        'cognee.modules.data.methods': _module(
            'cognee.modules.data.methods', create_authorized_dataset=deps.create_authorized_dataset,
            get_datasets_by_name=deps.get_datasets_by_name),
        'cognee.modules.data.models': _module('cognee.modules.data.models'),
        'cognee.modules.data.models.Data': _module('cognee.modules.data.models.Data',
                                                   Data=deps.Data),
        'cognee.modules.data.models.Dataset': _module('cognee.modules.data.models.Dataset',
                                                      Dataset=deps.Dataset),
        'cognee.modules.ingestion': _module('cognee.modules.ingestion'),
        'cognee.modules.ingestion.identify': _module(
            'cognee.modules.ingestion.identify', content_hash_predicates=deps.content_hash_predicates),
        'cognee.modules.pipelines': _module('cognee.modules.pipelines'),
        'cognee.modules.pipelines.models': _module('cognee.modules.pipelines.models'),
        'cognee.modules.pipelines.models.DataItemStatus': _module(
            'cognee.modules.pipelines.models.DataItemStatus',
            is_data_item_completed=deps.is_data_item_completed),
        'cognee.modules.session_lifecycle': _module('cognee.modules.session_lifecycle'),
        'cognee.modules.session_lifecycle.metrics': _module(
            'cognee.modules.session_lifecycle.metrics', SessionStatus=lambda value: value,
            accumulate_usage=deps.accumulate_usage, ensure_and_touch_session=deps.ensure_and_touch_session,
            get_session_row=deps.get_session_row, mark_ended=deps.mark_ended),
        'cognee.modules.users': _module('cognee.modules.users'),
        'cognee.modules.users.methods': _module('cognee.modules.users.methods',
                                                get_authenticated_user=lambda: None),
        'cognee.modules.users.models': _module('cognee.modules.users.models',
                                               User=type('User', (), {})),
    }
    path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
    spec = importlib.util.spec_from_file_location('_session_api_pr102', path)
    module = importlib.util.module_from_spec(spec)
    context = patch.dict(sys.modules, stubs)
    context.start()
    spec.loader.exec_module(module)
    module.get_session_row = deps.get_session_row
    return module, deps, stubs, context


@pytest.fixture
def session_env():
    module, deps, stubs, context = _session_env()
    try:
        yield module, deps, stubs
    finally:
        context.stop()


def _turn_payload(**overrides):
    values = dict(session_id='popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb', dataset_name='ds',
                  role='agent', status='completed', tools=[], model='', tokens_in=0,
                  tokens_out=0, cost_usd=0, cost_reported=False, memories_saved=0,
                  outcome='completed', reason='', errors=[])
    values.update(overrides)
    return SimpleNamespace(**values)


def test_retention_omits_error_text_and_private_content(session_env):
    module, deps, _ = session_env
    user = SimpleNamespace(id='owner', email=module.DEFAULT_USER_EMAIL)
    payload = _turn_payload(status='failed', outcome='blocked', reason='network_wait_expired',
                            errors=['private details'], tools=[SimpleNamespace(name='memory.capture',
                                status='error', phase='save', output_chars=0, recall_outcome=None, error_type=None)])
    asyncio.run(module.session_event(payload, Mock(), user))
    (key, value), options = deps.cache.set_value.call_args
    assert key == 'popot-result:owner:' + payload.session_id
    assert options == {'ttl': 90 * 86400}
    assert json.loads(value) == dict(outcome='blocked', reason='network_wait_expired', role='agent',
                                     tool_error=False, memory_error=True)
    deps.cache.set_value.reset_mock()
    user.email = 'another@example.com'
    asyncio.run(module.session_event(payload, Mock(), user))
    deps.cache.set_value.assert_not_called()


def test_result_cache_failure_preserves_completion_and_logs_only_error_type(session_env, caplog):
    module, deps, _ = session_env
    user = SimpleNamespace(id='owner', email=module.DEFAULT_USER_EMAIL)
    payload = _turn_payload()
    deps.cache.set_value.side_effect = RuntimeError('private cache details')
    result = asyncio.run(module.session_event(payload, Mock(), user))
    assert result == {'status': 'completed', 'session_id': payload.session_id}
    assert 'AX status retention failed (RuntimeError)' in caplog.messages
    assert 'private cache details' not in caplog.text


def test_finish_session_metrics_and_feedback_branches(session_env):
    module, deps, _ = session_env
    user = SimpleNamespace(id='u1', email=module.DEFAULT_USER_EMAIL)
    tasks = SimpleNamespace(add_task=Mock())
    sm = SimpleNamespace(is_auto_feedback_enabled=Mock(return_value=True))
    payload = _turn_payload()

    inspection = module.MemoryInspection(query='q', context_chars=0, attempts=0,
                                         with_memory=0, results=[], requests=[])
    progress = module.MemoryProgress(inspection=inspection, read='empty', chunks=0,
                                     write='skipped', notes=[])
    deps.cache.get_value.return_value = progress.model_dump_json()
    asyncio.run(module._finish_session(payload, tasks, user, 'ds-id', sm))
    deps.schedule_feedback.assert_awaited_once()
    deps.mark_ended.assert_awaited_once()
    deps.metrics.agent.assert_called_once_with(payload)
    deps.metrics.turn.assert_called_once()
    deps.observe_turn.assert_called_once()

    # Valid progress without an inspection skips observe_turn.
    deps.metrics.turn.reset_mock(); deps.observe_turn.reset_mock()
    deps.cache.get_value.return_value = module.MemoryProgress(
        read='empty', chunks=0, write='skipped', notes=[]).model_dump_json()
    asyncio.run(module._finish_session(payload, tasks, user, 'ds-id', sm))
    deps.metrics.turn.assert_called_once()
    deps.observe_turn.assert_not_called()

    # Empty progress and non-default email paths.
    deps.schedule_feedback.reset_mock()
    deps.metrics.turn.reset_mock()
    deps.observe_turn.reset_mock()
    deps.cache.get_value.return_value = None
    other_user = SimpleNamespace(id='u2', email='other@example.com')
    asyncio.run(module._finish_session(payload, tasks, other_user, 'ds-id', sm))
    deps.schedule_feedback.assert_not_awaited()
    deps.metrics.turn.assert_not_called()

    # Cache failure is logged and swallowed.
    deps.cache.get_value.side_effect = RuntimeError('cache down')
    asyncio.run(module._finish_session(payload, tasks, user, 'ds-id', sm))
    deps.cache.get_value.side_effect = None

    # Non-turn session returns before cache handling.
    deps.schedule_feedback.reset_mock()
    deps.mark_ended.reset_mock()
    asyncio.run(module._finish_session(_turn_payload(session_id='custom'), tasks, user, 'ds-id', sm))
    deps.schedule_feedback.assert_not_awaited()
    deps.mark_ended.assert_awaited_once()


def test_memory_metrics_and_provider_diagnostics(session_env):
    module, deps, stubs = session_env
    response = asyncio.run(module.memory_metrics())
    assert response.body == b'metrics\nhealth_metrics\n'
    assert response.media_type == 'text/plain; version=0.0.4'

    user = SimpleNamespace(id='u1', email=module.DEFAULT_USER_EMAIL)
    deps.provider_diagnostics.return_value = {'trace': 'ok'}
    assert asyncio.run(module.session_provider_diagnostics('a' * 16, user=user, at=1700000000000)) == {'trace': 'ok'}
    call_args = deps.provider_diagnostics.call_args.args
    assert call_args[:3] == ('a' * 16, None, datetime.fromtimestamp(1700000000, timezone.utc))
    call = module.session_provider_diagnostics('a' * 16, user=user, at=0)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 422
    call = module.session_provider_diagnostics('a' * 16, user=user, at=None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 422

    other = SimpleNamespace(id='u2', email='other@example.com')
    call = module.session_provider_diagnostics('a' * 16, user=other, at=1)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404


class _FakeSocket:
    def __init__(self, *args, **kwargs):
        self.sent = None
        self.response = json.dumps({'ok': True}).encode()
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def settimeout(self, value):
        self.timeout = value
    def connect(self, path):
        self.path = path
    def sendall(self, payload):
        self.sent = payload
    def makefile(self, mode):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, _size=None):
                return self.response
        handle = Response()
        handle.response = self.response
        return handle


def test_workflow_request_and_routes(session_env, monkeypatch):
    module, deps, stubs = session_env
    monkeypatch.setenv('AX_SESSIONS_SOCKET', '/tmp/session.sock')
    with patch('socket.socket', _FakeSocket):
        assert module._workflow_request({'worker': 'x'}) == {'ok': True}

    user = SimpleNamespace(id='u1', email=module.DEFAULT_USER_EMAIL)
    module._local_dashboard = lambda _request: True
    module._workflow_request = lambda payload: (200, {'payload': payload})
    deps.get_session_row.return_value = SimpleNamespace(
        started_at=datetime(2026, 1, 1), ended_at=None, dataset_id='ds-id', user_id='u1')
    response = asyncio.run(module.workflow_card('popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb',
                                                SimpleNamespace(), user))
    assert response.status_code == 200
    assert json.loads(response.body)['payload']['worker'] == 'a' * 16

    module._workflow = AsyncMock(return_value={'ok': True})
    request = SimpleNamespace()
    assert not any(method == 'post' and '/workflow' in path for method, path in module.app.routes)

    call = module.workflow_artifact('s', 'bad', 'bad', request, user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 422
    assert asyncio.run(module.workflow_artifact('s', 'a' * 16, 'c' * 64, request, user)) == {'ok': True}
    module._workflow.assert_awaited_with('s', request, user, artifact=['a' * 16, 'c' * 64])

    call = module._memory_owner('bad', user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404


def test_document_status_and_rate_passage_branches(session_env):
    module, deps, stubs = session_env
    user = SimpleNamespace(id='u1', email=module.DEFAULT_USER_EMAIL)
    notes = [SimpleNamespace(kind='fact', text='Hello')]
    rows = [
        ('d0', 'invalid', None),
        ('d1', {'popot_memory': {'record': {'memories': [{'kind': 'fact', 'text': 'other'}]}}}, {}),
        ('d2', {'popot_memory': {'record': {'memories': [{'kind': 'fact', 'text': 'Hello'}]}}},
         {'cognify_pipeline': {'ds-id': {'status': 'completed'}}}),
    ]

    class Result:
        def __iter__(self):
            return iter(rows)

    class Session:
        async def execute(self, _statement):
            return Result()

    deps.relational_engine.get_async_session = Mock(return_value=_async_context(Session()))
    deps.is_data_item_completed.return_value = True
    assert asyncio.run(module._document_status(user, 'ds-id', notes)) == {'document': 'd2', 'indexed': True}
    rows = []
    deps.relational_engine.get_async_session = Mock(return_value=_async_context(Session()))
    assert asyncio.run(module._document_status(user, 'ds-id', notes)) == {}

    module._local_dashboard = lambda _request: True
    module._memory_owner = AsyncMock(return_value=(SimpleNamespace(ended_at=None, dataset_id='ds-id'), 'key'))
    deps.cache.get_value.return_value = 'raw'
    vote = SimpleNamespace(rank=1, id='x', vote='helpful')
    vote_request = SimpleNamespace()
    call = module.rate_passage('s', vote, vote_request, user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 409


def test_memory_progress_route_branches(session_env):
    module, deps, _ = session_env
    user = SimpleNamespace(id='u1', email=module.DEFAULT_USER_EMAIL)
    request = SimpleNamespace()
    module._local_dashboard = lambda _request: False
    call = module.memory_progress('popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb', request, user)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call)
    assert exc.value.status_code == 404

    class ScalarSession:
        async def scalar(self, _statement):
            return 'project-name'

    deps.relational_engine.get_async_session = Mock(side_effect=lambda: _async_context(ScalarSession()))
    module._local_dashboard = lambda _request: True
    row = SimpleNamespace(dataset_id='ds-id', ended_at=None)
    module._memory_owner = AsyncMock(return_value=(row, 'key'))
    deps.cache.get_value.return_value = None
    deps.feedback_status.return_value = None
    response = asyncio.run(module.memory_progress('popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb', request, user))
    assert json.loads(response.body)['active'] is True

    inspection = module.MemoryInspection(
        query='q', context_chars=0, attempts=0, with_memory=0, results=[],
        requests=[module.ModelExchange(id='d' * 32, included=True, elapsed_ms=0,
                                       response='mentions r1', tools=[], error='')])
    progress = module.MemoryProgress(
        inspection=inspection, read='useful', chunks=1, write='accepted',
        notes=[module.MemoryNote(kind='fact', text='note')])
    deps.cache.get_value.return_value = progress.model_dump_json()
    deps.feedback_status.return_value = {'state': 'completed'}
    deps.reviewable.return_value = [{'id': 'r1', 'rank': 1, 'text': 'passage'}]
    deps.ratings.return_value = {'passage': 'helpful'}
    module._document_status = AsyncMock(return_value={'document': 'doc-1', 'indexed': True})
    row.ended_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    response = asyncio.run(module.memory_progress('popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb', request, user))
    data = json.loads(response.body)
    assert data['feedback'] == {'state': 'completed'}
    assert data['inspection']['results'] == []
    assert data['inspection']['requests'][0]['id'] == 'd' * 32
    assert data['document'] == 'doc-1'
    assert data['indexed'] is True

    # Closed turn without inspection or accepted notes skips review and document status.
    deps.cache.get_value.return_value = module.MemoryProgress(
        inspection=None, read='empty', chunks=0, write='skipped', notes=[]).model_dump_json()
    deps.feedback_status.return_value = None
    module._document_status.reset_mock()
    response = asyncio.run(module.memory_progress('popot-aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb', request, user))
    data = json.loads(response.body)
    assert data['active'] is False
    assert data['write'] == 'skipped'
    module._document_status.assert_not_awaited()
