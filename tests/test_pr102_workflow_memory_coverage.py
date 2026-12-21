"""Coverage for feedback scheduling, turn-memory helpers, and delegation blocks."""
import asyncio
import json
import sys
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ax_local.api import delegation
from ax_local.api.delegation import A2AError, DelegationService
from memory import feedback
from popot_agents.worker import turn_memory as tm


def test_feedback_package_import_and_status_branches(monkeypatch):
    source = Path(feedback.__file__).read_text()
    namespace = {'__package__': None, '__file__': feedback.__file__, '__name__': 'feedback_probe'}
    monkeypatch.syspath_prepend(str(Path(feedback.__file__).parent))
    exec(compile(source, feedback.__file__, 'exec'), namespace)
    assert 'feedback_status' in namespace

    class Cache:
        def __init__(self, value):
            self.value = value

        async def get_value(self, key):
            return self.value

    assert asyncio.run(feedback.feedback_status(Cache(None), 'key')) is None
    status = {'state': 'completed'}
    assert asyncio.run(feedback.feedback_status(Cache(json.dumps(status)), 'key')) == status


def test_feedback_schedule_failure_and_run_branches(monkeypatch):
    async def failing_store(*args, **kwargs):
        raise RuntimeError('store down')

    monkeypatch.setattr(feedback, '_store', failing_store)
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    payload = SimpleNamespace(session_id='session', outcome='completed', reason='', tools=[])
    manager = SimpleNamespace(is_auto_feedback_enabled=lambda: True)
    asyncio.run(feedback.schedule_feedback(Mock(), payload, SimpleNamespace(id='user'), 'dataset', manager))

    class Result:
        def __init__(self, status, extraction=None, distill=None):
            self.status = status
            self.stages = []
            self.extraction = extraction
            self.distill = distill

        def stage(self, name):
            return {'extract_agent_context': self.extraction, 'distill_sessions': self.distill}.get(name)

    def fake_modules(improve):
        cognee = types.ModuleType('cognee')
        cognee.__path__ = []
        api = types.ModuleType('cognee.api')
        api.__path__ = []
        v1 = types.ModuleType('cognee.api.v1')
        v1.__path__ = []
        improve_mod = types.ModuleType('cognee.api.v1.improve')
        improve_mod.improve = improve
        cognee.api = api
        api.v1 = v1
        v1.improve = improve_mod
        return patch.dict(sys.modules, {
            'cognee': cognee, 'cognee.api': api, 'cognee.api.v1': v1,
            'cognee.api.v1.improve': improve_mod})

    store = AsyncMock(return_value=None)
    with patch.object(feedback, '_store', store), \
            fake_modules(AsyncMock(return_value=Result('completed'))):
        asyncio.run(feedback._run_feedback('key', 'user', 'dataset', 'session'))
    assert store.call_args.kwargs == {'state': 'skipped', 'stage': 'improve'}

    store = AsyncMock(side_effect=RuntimeError('status unavailable'))
    result = Result('completed',
                    extraction=SimpleNamespace(status='completed', counts={'lessons': 2}),
                    distill=SimpleNamespace(status='running'))
    with patch.object(feedback, '_store', store), \
            fake_modules(AsyncMock(return_value=result)):
        asyncio.run(feedback._run_feedback('key', 'user', 'dataset', 'session'))


def test_turn_memory_provenance_review_flags_and_pack_recall():
    assert tm._provenance({'external_metadata': '{bad'}) == {}
    record = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'memories': [{'kind': 'check'}]}
    entry = {'warnings': []}
    tm._review_flags('', record, entry, {})
    assert entry['warnings'] == []

    provenance = json.dumps({'popot_memory': {'record': {
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'memories': [], 'references': ['https://github.com/org/repo', 'https://example.test']}}})
    chunks, entries, warming = tm.pack_recall([
        'not-a-dict',
        {'source': 'system', 'text': 'ignored'},
        {'text': 'FLAG=one FLAG=one',
         'raw': {'id': 'a' * 36, 'external_metadata': provenance}},
        {'text': 'FLAG=two', 'raw': {}},
    ])
    assert warming is False
    assert any(item.get('source') == 'https://github.com/org/repo' for item in entries)
    assert len(chunks) == 2


def test_turn_memory_record_request_and_rejected_document():
    obj = tm.TurnMemory.__new__(tm.TurnMemory)
    obj.recall_context = None
    obj.progress = {'inspection': {
        'attempts': 0, 'with_memory': 0,
        'requests': [{'id': str(index)} for index in range(20)]}}
    obj.record_request('request', [], {}, None, 0.01)
    requests = obj.progress['inspection']['requests']
    assert len(requests) == 20
    assert requests[0]['id'] == '0'
    assert requests[1]['id'] == '2'

    obj = tm.TurnMemory.__new__(tm.TurnMemory)
    obj.evidence = {'call-1': 'the quoted tool output'}
    obj.evidence_sources = {'call-1': {'source_type': 'observation', 'tool': 'bash'}}
    obj.task = 'task'
    obj.dataset = 'project-a'
    obj.role = 'backend_engineer'
    obj.tools = []
    obj.progress = {}
    obj.session_started = False
    obj.scope_changed = False
    obj.saved_count = 0
    obj.client = SimpleNamespace(remember=Mock(return_value={'status': 'failed'}))
    result = {'memories': [{'kind': 'fact', 'source': 'call-1', 'text': 'A durable fact',
                            'quote': 'quoted tool output'}]}
    with pytest.raises(RuntimeError, match='Cognee rejected'):
        obj.save(result)


def test_delegation_publication_block_recording_and_submit_rejection():
    metadata = {}
    config = {'_ax_role': 'backend_engineer',
              '_ax_delegation': {'outcome': {'reason': 'publication_approval_required'}}}
    DelegationService._record_child_block(metadata, 'sid', config)
    assert metadata['publicationBlock'] == {'session': 'sid', 'reason': 'publication_approval_required'}

    service = object.__new__(DelegationService)
    service.lock = threading.RLock()
    service._message_input = lambda message, root: ('mid', 'task', None)
    service._probe_request = lambda grant, message, token: (None, False, 60)
    service._authorized = lambda token, role: grant
    service._existing_submission = lambda parent_id, message_id, fingerprint: None
    grant = SimpleNamespace(session_id='parent', root_id='root', config={},
                            run=SimpleNamespace(metadata={'publicationBlock': {
                                'session': 'child', 'reason': 'publication_approval_required'}}))
    with pytest.raises(A2AError, match='publication reconciliation'):
        service._submit(grant, 'backend_engineer', {'message': {'role': 'user', 'content': 'do'}}, token='tok')


def test_delegation_await_children_restores_siblings_on_questions():
    parent = 'c' * 16
    child_a, child_b = 'a' * 16, 'b' * 16
    saved = {'role': 'backend_engineer', 'roleConfig': {'_ax_delegation': {
        'parent_session_id': parent, 'state': 'TASK_STATE_COMPLETED',
        'outcome': {'status': 'completed'}}}}

    class Store:
        def get(self, sid):
            return saved if sid in {child_a, child_b} else None

    service = object.__new__(DelegationService)
    service.closed = False
    service.lock = threading.RLock()
    service.jobs = {}
    service.grants = {}
    service.store = Store()
    service.retained = set()
    service.graph = Mock()
    checkpoint = {
        'failed_delegations': [[['backend_engineer', 'fix'], {'session_id': child_a, 'pending': True}]],
        'await_tasks': {'session_ids': [child_b], 'wait_for': 'all'},
        'outcome': {'questions': [{'id': 'q', 'question': 'why?'}]},
    }
    restored = {}

    class Worker:
        def get_checkpoint(self):
            return checkpoint

        def restore(self, history, **options):
            restored.update(options)

    assert service.await_children(parent, Worker(), [], time.monotonic() + 3) is True
    assert set(restored['checkpoint']['completed_delegations']) == {child_a, child_b}


def test_delegation_execute_marks_retained_chat_awaiting_input(monkeypatch):
    class Chat:
        awaiting_user_input = False
        closed = False
        after_turn = Mock()
        close = Mock()

    job = SimpleNamespace(
        session_id='d' * 16,
        config={'_ax_role': 'backend_engineer', 'agent': 'fake',
                '_ax_delegation': {'state': 'TASK_STATE_COMPLETED'}},
        task='task',
        run=SimpleNamespace(persistent=False, canceled=threading.Event(), metadata={}),
        chat=Chat(), canceled=threading.Event(), messages=[], deadline=time.monotonic() + 10)
    service = object.__new__(DelegationService)
    service.closed = False
    service.lock = threading.RLock()
    service.retained = {}
    service.jobs = {}
    service.runners = {'fake': object()}
    service.store = SimpleNamespace(acknowledge_interventions=Mock(), get=lambda sid: None)
    service._startup_remaining = Mock(return_value=10)
    service._remaining = Mock(return_value=10)
    service._save = Mock()
    service._cancel_children = Mock()
    service._release_admission = Mock()
    monkeypatch.setattr(delegation, 'role_policy', lambda config: None)
    monkeypatch.setattr(delegation, 'emit_progress', lambda *args, **kwargs: None)
    monkeypatch.setattr(delegation, 'run_child', lambda *args: {
        'answer': 'done',
        'outcome': {'status': 'partial', 'reason': 'publication_approval_required',
                    'evidence': [], 'errors': [], 'remaining_work': []}})
    service._execute_observed(job)
    job.chat.after_turn.assert_called_once_with()
    assert job.config['_ax_delegation']['resumable'] is True
    assert job.session_id in service.retained
