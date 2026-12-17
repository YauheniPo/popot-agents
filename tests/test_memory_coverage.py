"""Verify Cognee session registration and backup-preserving reindex behavior."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

import pytest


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
    client.remember.assert_called_once_with('legacy note', 'test-ds', run_in_background=False)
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
                user = type('User', (), {'id': 'user-1'})()
                return await session_event(payload, user=user)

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
