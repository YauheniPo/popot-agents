"""Verify Cognee session registration and backup-preserving reindex behavior."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

import pytest

from memory import feedback


def _stub_cognee_modules():
    """Build and register stub modules so session_api.py can be loaded."""
    stubs = {}

    # cognee.modules.users.models
    user_mod = ModuleType('cognee.modules.users.models')

    class User:
        def __init__(self, id='user-1'):
            self.id = id

    user_mod.User = User
    stubs['cognee.modules.users.models'] = user_mod

    # cognee.modules.users.methods
    users_methods = ModuleType('cognee.modules.users.methods')

    async def get_authenticated_user():
        return User()

    users_methods.get_authenticated_user = get_authenticated_user
    stubs['cognee.modules.users.methods'] = users_methods

    # cognee.modules.data.methods
    data_methods = ModuleType('cognee.modules.data.methods')

    class Dataset:
        id = 'ds-1'

    async def create_authorized_dataset(name, user):
        return Dataset()

    async def get_datasets_by_name(names, user_id):
        return []

    data_methods.create_authorized_dataset = create_authorized_dataset
    data_methods.get_datasets_by_name = get_datasets_by_name
    stubs['cognee.modules.data.methods'] = data_methods

    # cognee.modules.session_lifecycle.metrics
    metrics_mod = ModuleType('cognee.modules.session_lifecycle.metrics')

    async def accumulate_usage(**kwargs):
        return None

    async def ensure_and_touch_session(**kwargs):
        return None

    async def get_session_row(**kwargs):
        return None

    async def mark_ended(**kwargs):
        return None

    class SessionStatus:
        completed = 'completed'
        def __init__(self, value):
            self.value = value

    metrics_mod.SessionStatus = SessionStatus
    metrics_mod.accumulate_usage = accumulate_usage
    metrics_mod.ensure_and_touch_session = ensure_and_touch_session
    metrics_mod.get_session_row = get_session_row
    metrics_mod.mark_ended = mark_ended
    stubs['cognee.modules.session_lifecycle.metrics'] = metrics_mod

    # cognee.infrastructure.session.get_session_manager
    session_mod = ModuleType('cognee.infrastructure.session.get_session_manager')

    class SessionManager:
        async def add_agent_trace_step(self, **kwargs):
            return None

    def get_session_manager(**kwargs):
        return SessionManager()

    session_mod.get_session_manager = get_session_manager
    session_mod.SessionManager = SessionManager
    stubs['cognee.infrastructure.session.get_session_manager'] = session_mod

    api_client = ModuleType('cognee.api.client')
    api_client.app = routes = type('App', (), {})()
    routes.post = lambda path: lambda handler: register(path, handler)
    routes.get = routes.post
    routes.handlers = {}

    def register(path, handler):
        routes.handlers[path] = handler
        return handler

    fastapi = ModuleType('fastapi')
    stubs['feedback'] = feedback
    fastapi.BackgroundTasks = object
    fastapi.Depends = lambda dependency: dependency
    stubs['fastapi'] = fastapi
    stubs['cognee.api.client'] = api_client

    # Package parents
    stubs['cognee'] = ModuleType('cognee')
    stubs['cognee.infrastructure'] = ModuleType('cognee.infrastructure')
    stubs['cognee.infrastructure.session'] = ModuleType('cognee.infrastructure.session')
    stubs['cognee.modules'] = ModuleType('cognee.modules')
    stubs['cognee.modules.users'] = ModuleType('cognee.modules.users')
    stubs['cognee.modules.data'] = ModuleType('cognee.modules.data')
    stubs['cognee.modules.session_lifecycle'] = ModuleType('cognee.modules.session_lifecycle')
    stubs['cognee.api'] = ModuleType('cognee.api')

    # Register all in sys.modules
    original = {}
    for name, mod in stubs.items():
        original[name] = sys.modules.get(name)
        sys.modules[name] = mod

    return stubs, original


def _restore_modules(original):
    for name, mod in original.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


class _FakePayload:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


@pytest.fixture
def legacy_archive():
    return {'version': 1, 'datasets': [{
        'id': 'ds1', 'name': 'test-ds',
        'documents': [{'row': {'id': 'doc1'}, 'text': 'legacy note', 'imported': False}],
    }]}


@pytest.mark.parametrize('upstream_status', ('completed', 'failed'))
def test_reindex_preserves_backup_across_indexing_results(tmp_path, legacy_archive, upstream_status):
    from memory.reindex import apply_archive

    path = tmp_path / 'archive.json'
    client = Mock()
    client.remember.return_value = {'status': upstream_status}

    def delete(dataset, document):
        assert (dataset, document) == ('ds1', 'doc1')
        saved = json.loads(path.read_text())
        assert saved['datasets'][0]['documents'][0]['text'] == 'legacy note'

    if upstream_status == 'failed':
        with pytest.raises(RuntimeError, match='Cognee indexing did not complete'):
            apply_archive(legacy_archive, path, client, delete)
    else:
        apply_archive(legacy_archive, path, client, delete)
    client.remember.assert_called_once_with('legacy note', 'test-ds', run_in_background=False, replaces_document_id='doc1')
    saved = json.loads(path.read_text())['datasets'][0]['documents'][0]
    assert saved['deleted']
    assert saved['imported'] == (upstream_status == 'completed')


def test_reindex_cli_resumes_from_requested_backup(tmp_path, legacy_archive, monkeypatch):
    from memory import reindex

    backup = tmp_path / 'backup.json'
    backup.write_text(json.dumps(legacy_archive))
    monkeypatch.setattr(sys, 'argv', ['reindex.py', '--dataset', 'test-ds', '--backup', str(backup), '--apply'])
    monkeypatch.setenv('DEFAULT_USER_PASSWORD', 'fixture-password')
    with patch.object(reindex, 'CogneeMemory') as memory, patch.object(reindex, 'apply_archive') as apply:
        client = memory.return_value
        client._request.return_value = [{'name': 'test-ds', 'id': 'ds1'}]
        reindex.main()
        client._request.assert_called_once_with('/api/v1/datasets')
        assert apply.call_args.args[:3] == (legacy_archive, backup, client)


def test_registered_session_route_accepts_terminal_events():
    stubs, original = _stub_cognee_modules()

    # Remove any cached memory.session_api so we reload with stubs
    sys.modules.pop('memory.session_api', None)
    sys.modules.pop('session_api_covered', None)

    try:
        module_path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
        spec = importlib.util.spec_from_file_location('session_api_covered', module_path)
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)

        session_event = stubs['cognee.api.client'].app.handlers['/api/v1/popot/session']
        assert session_event.__defaults__ == (stubs['cognee.modules.users.methods'].get_authenticated_user,)

        loop = asyncio.new_event_loop()
        try:
            async def run_case(tools, status):
                payload = _FakePayload(
                    session_id='popot-test-1',
                    dataset_name='test-ds',
                    role='agent',
                    status=status,
                    tools=tools,
                    model='',
                    tokens_in=0,
                    tokens_out=0,
                    cost_usd=0.0,
                    cost_reported=False,
                    errors=[],
                    memories_saved=0,
                    outcome=None,
                    reason='',
                )
                user = type('User', (), {'id': 'user-1', 'email': 'default_user@example.com'})()
                return await session_event(payload, tasks=Mock(), user=user)

            class Tool:
                def __init__(self, name, status, output_chars, recall_outcome=None,
                             error_type=None, phase=None):
                    self.name = name
                    self.status = status
                    self.output_chars = output_chars
                    self.recall_outcome = recall_outcome
                    self.error_type = error_type
                    self.phase = phase

            # Case 1: payload.tools truthy (line 54), status != 'running' (lines 83, 100)
            result = loop.run_until_complete(
                run_case([Tool('test', 'success', 10)], 'completed')
            )
            assert result['status'] == 'completed'

            # Case 2: payload.tools empty (line 54 falsy), status != 'running' (lines 83, 100)
            result2 = loop.run_until_complete(
                run_case([], 'failed')
            )
            assert result2['status'] == 'failed'
        finally:
            loop.close()
    finally:
        _restore_modules(original)
        sys.modules.pop('session_api_covered', None)
        sys.modules.pop('memory.session_api', None)


def test_workflow_routes_are_read_only_and_require_dashboard_and_owned_turn(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from starlette.exceptions import HTTPException

    stubs, original = _stub_cognee_modules()
    try:
        stubs['fastapi'].HTTPException = HTTPException
        module_path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
        spec = importlib.util.spec_from_file_location('workflow_session_api', module_path)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        user = SimpleNamespace(email='default_user@example.com', id='user')
        request = SimpleNamespace(method='POST', headers={}, client=SimpleNamespace(host='gateway'))
        monkeypatch.setattr('socket.gethostbyname_ex', lambda _: ('', [], ['gateway']))
        api.get_session_row = AsyncMock(return_value=None)
        api._workflow_request = Mock(return_value=(200, {'rows': []}))
        sid = 'popot-' + 'a' * 16 + '-' + 'b' * 16
        summary = Mock(return_value={'turns': {}, 'completed': 0, 'failed': 0})
        monkeypatch.setitem(sys.modules, 'turn_status', SimpleNamespace(summary=summary))
        monkeypatch.setenv('SYSTEM_ROOT_DIRECTORY', '/fixture')
        pending = api.turn_status(request, '24h', user)
        with pytest.raises(HTTPException):
            asyncio.run(pending)
        summary.assert_not_called()
        assert not hasattr(api, 'continue_workflow')
        assert not hasattr(api, 'approve_workflow_publication')

        def submit():
            return asyncio.run(api.workflow_card(sid, request, user))

        with pytest.raises(HTTPException):
            submit()
        request.headers['origin'] = 'http://localhost:3001'
        with pytest.raises(HTTPException):
            submit()
        response = asyncio.run(api.turn_status(request, '7d', user))
        assert response.headers['cache-control'] == 'no-store'
        summary.assert_called_once_with(Path('/fixture/databases'), 'user', '7d', api._workflow_request)
        api.get_session_row.assert_awaited_once_with(session_id=sid, user_id='user')
        api.get_session_row.return_value = SimpleNamespace(started_at=datetime.fromtimestamp(100, timezone.utc))
        request.client.host = 'worker'
        with pytest.raises(HTTPException):
            submit()
        request.client.host = 'gateway'
        user.email = 'other@example.com'
        with pytest.raises(HTTPException):
            submit()
        api._workflow_request.assert_not_called()
        user.email = 'default_user@example.com'
        request.method = 'GET'
        assert submit().status_code == 200
        api._workflow_request.assert_called_once_with({'worker': 'a' * 16, 'at': 100, 'artifact': None})
        api._workflow_request.return_value = (200, {'content': 'fixture'})
        assert asyncio.run(api.workflow_artifact(sid, 'a' * 16, 'e' * 64, request, user)).status_code == 200
        api._workflow_request.side_effect = OSError()
        workflow = api.workflow_card(sid, request, user)
        with pytest.raises(HTTPException) as unavailable:
            asyncio.run(workflow)
        assert unavailable.value.status_code == 503
    finally:
        _restore_modules(original)


def test_memory_snapshot_is_private_and_rejects_late_reports(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from starlette.exceptions import HTTPException

    stubs, original = _stub_cognee_modules()
    try:
        stubs['fastapi'].HTTPException = HTTPException
        cache = SimpleNamespace(set_value=AsyncMock())
        monkeypatch.setitem(sys.modules, 'cognee.infrastructure.databases.cache.get_cache_engine',
                            SimpleNamespace(get_cache_engine=lambda: cache))
        path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
        spec = importlib.util.spec_from_file_location('progress_session_api', path)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        user = SimpleNamespace(id='owner')
        sid = 'popot-' + 'a' * 16 + '-' + 'b' * 16
        row = SimpleNamespace(user_id='other', dataset_id='project', ended_at=None)
        api.get_session_row = AsyncMock(return_value=row)
        event = api.MemoryProgress(read='useful', chunks=2, write='saving',
                                   notes=[{'kind': 'check', 'text': 'Test the cache'}])
        inspector = {'query': 'Where are the tests?', 'attempts': 1, 'with_memory': 1,
                     'context_chars': 90, 'elapsed_ms': 14,
                     'requests': [{'id': 'a' * 32, 'included': True, 'elapsed_ms': 400,
                                   'response': 'tests/', 'tools': [], 'error': ''}],
                     'results': [{'id': 'b' * 64, 'rank': 1, 'decision': 'selected', 'chars': 15}]}
        event = api.MemoryProgress(**{**event.model_dump(), 'inspection': inspector})
        assert event.inspection.requests[0].included
        denied_call = api.report_memory(sid, event, user)
        with pytest.raises(HTTPException) as denied:
            asyncio.run(denied_call)
        assert denied.value.status_code == 404
        cache.set_value.assert_not_awaited()
        row.user_id = 'owner'
        assert asyncio.run(api.report_memory(sid, event, user)) == {'ok': True}
        cache.set_value.assert_awaited_once_with('popot-memory:owner:project:' + sid,
                                                 event.model_dump_json(), ttl=604800)
        row.ended_at = 'closed'
        closed_call = api.report_memory(sid, event, user)
        with pytest.raises(HTTPException) as closed:
            asyncio.run(closed_call)
        assert closed.value.status_code == 409
        from memory import health
        store = health.HealthStore(tmp_path / 'ratings.db')
        monkeypatch.setitem(sys.modules, 'health', health)
        monkeypatch.setitem(sys.modules, 'health_api', SimpleNamespace(store=store))
        api._local_dashboard = Mock(return_value=False)
        vote = api.PassageRating(id='b' * 64, rank=1, vote='helpful')
        event.inspection.results[0].text = 'Test the cache!'
        cache.get_value = AsyncMock(return_value=event.model_dump_json())
        first_rate = api.rate_passage(sid, vote, None, user)
        with pytest.raises(HTTPException):
            asyncio.run(first_rate)
        api._local_dashboard.return_value = True
        second_rate = api.rate_passage(sid, vote.model_copy(update={'rank': 2}), None, user)
        with pytest.raises(HTTPException):
            asyncio.run(second_rate)
        result = asyncio.run(api.rate_passage(sid, vote, None, user))
        assert result['helpful'] == 1
        assert result['vote'] == 'helpful'
        with pytest.raises(ValueError):
            api.MemoryProgress(read='empty', chunks=0, write='saving',
                               notes=[{'kind': 'check', 'text': 'x', 'evidence_quote': 'private'}])
    finally:
        _restore_modules(original)
