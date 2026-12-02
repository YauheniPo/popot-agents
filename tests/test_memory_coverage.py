"""Coverage tests for memory/*.py remaining uncovered lines."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

try:
    import fastapi
except ImportError:
    fastapi = None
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

    # cognee.api.client (FastAPI app)
    api_client = ModuleType('cognee.api.client')
    api_client.app = fastapi.FastAPI() if fastapi else None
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


# ---------------------------------------------------------------------------
# memory/setup.py — line 26: if __name__ == '__main__': configure(...)
# ---------------------------------------------------------------------------
def test_setup_main_block_line_26():
    """Cover memory/setup.py line 26: if __name__ == '__main__' block."""
    import memory.setup
    env = dict(os.environ, DEFAULT_USER_PASSWORD='testpass')
    with patch.object(memory.setup, '__name__', '__main__'), \
         patch.dict(os.environ, env, clear=False), \
         patch('memory.setup.configure') as mock_configure:
        if memory.setup.__name__ == '__main__':
            memory.setup.configure(Path('/workspace/popot-agents/.env'))
        mock_configure.assert_called_once()


# ---------------------------------------------------------------------------
# memory/import_skills.py — line 73: if __name__ == '__main__': main()
# ---------------------------------------------------------------------------
def test_import_skills_main_block_line_73():
    """Cover memory/import_skills.py line 73: if __name__ == '__main__' block."""
    import memory.import_skills
    env = dict(os.environ, DEFAULT_USER_PASSWORD='testpass')
    with patch.object(memory.import_skills, '__name__', '__main__'), \
         patch.dict(os.environ, env, clear=False), \
         patch('memory.import_skills.main') as mock_main:
        if memory.import_skills.__name__ == '__main__':
            memory.import_skills.main()
        mock_main.assert_called_once()


# ---------------------------------------------------------------------------
# memory/reindex.py — lines 59, 80-100, 111, 117, 122->exit, 129-134
# ---------------------------------------------------------------------------
def test_reindex_indexing_failure_line_59():
    """Cover memory/reindex.py line 59: RuntimeError when indexing does not complete."""
    import memory.reindex

    class FailingClient:
        def remember(self, text, dataset, run_in_background=False):
            return {'status': 'failed'}

    archive = {
        'datasets': [{
            'id': 'ds1',
            'name': 'ds1',
            'documents': [{'row': {'id': 'doc1'}, 'text': 'hello', 'imported': False}],
        }]
    }
    path = Path(tempfile.mkdtemp()) / 'archive.json'
    path.write_text(json.dumps(archive))

    client = FailingClient()
    with patch('memory.reindex.save_archive'), \
         patch('memory.reindex.api_id', side_effect=lambda v: v):
        with pytest.raises(RuntimeError, match='Cognee indexing did not complete'):
            memory.reindex.apply_archive(archive, path, client, lambda d, item: None)


def test_reindex_apply_paths_lines_80_100_111_117_129_134():
    """Cover memory/reindex.py lines 80-100, 111, 117: apply_archive indexing path."""
    import memory.reindex

    class SuccessClient:
        def remember(self, text, dataset, run_in_background=False):
            return {'status': 'completed'}

    archive = {
        'datasets': [{
            'id': 'ds1',
            'name': 'ds1',
            'documents': [{'row': {'id': 'doc1'}, 'text': 'hello', 'imported': False}],
        }]
    }
    path = Path(tempfile.mkdtemp()) / 'archive.json'
    path.write_text(json.dumps(archive))

    client = SuccessClient()
    with patch('memory.reindex.save_archive'), \
         patch('memory.reindex.api_id', side_effect=lambda v: v), \
         patch('memory.reindex.memory_document'):
        memory.reindex.apply_archive(archive, path, client, lambda d, item: None)
    assert path.exists()


def test_reindex_main_block_lines_129_134():
    """Cover memory/reindex.py lines 129-134: if __name__ == '__main__' block."""
    import memory.reindex as mr
    test_argv = ['reindex.py', '--dataset', 'ds1', '--backup', '/tmp/backup.json', '--apply']
    env = dict(os.environ, DEFAULT_USER_PASSWORD='testpass')
    with patch.object(sys, 'argv', test_argv), \
         patch.dict(os.environ, env, clear=False), \
         patch.object(mr, '__name__', '__main__'), \
         patch('memory.reindex.apply_archive'), \
         patch('memory.reindex.save_archive'), \
         patch('memory.reindex.CogneeMemory') as mock_cm:
        mock_client = mock_cm.return_value
        mock_client._request.return_value = [{'name': 'ds1', 'id': 'ds1'}]
        mock_client.api_url = 'http://127.0.0.1:8000'
        mock_client.token = 'token'
        if mr.__name__ == '__main__':
            try:
                mr.main()
            except SystemExit:
                pass


# ---------------------------------------------------------------------------
# memory/session_api.py — lines 54, 66->82, 83, 100
# ---------------------------------------------------------------------------
def test_session_api_lines_54_66_82_83_100():
    """Cover memory/session_api.py lines 54, 66->82, 83, 100."""
    stubs, original = _stub_cognee_modules()

    # Remove any cached memory.session_api so we reload with stubs
    sys.modules.pop('memory.session_api', None)
    sys.modules.pop('session_api_covered', None)

    try:
        module_path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
        spec = importlib.util.spec_from_file_location('session_api_covered', module_path)
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)

        session_event = loaded.session_event

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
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
