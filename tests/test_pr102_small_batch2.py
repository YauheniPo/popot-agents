"""Coverage for workflow recovery, storage, server wiring and A2A routes."""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ax_local.api import a2a_sdk
from ax_local.api import publications as publications_module
from ax_local.api import server as ax_server
from popot_agents.orchestrator import main as orchestrator_main
from popot_agents.orchestrator import recovery
from popot_agents.orchestrator import workflow as workflow_module
from popot_agents.orchestrator import workflow_execution
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.workflow_config import POLICY
from popot_agents.worker import publication_journal  # noqa: F401  (ensures module path)


def test_recovery_child_actions_and_outcome():
    assert recovery.child_action({'pending': True}, set()) == 'collect'
    previous = {
        'outcome': {'remaining_work': [], 'reason': 'blocked'},
        'checkpoint': {'failed_delegations': [
            ('backend_engineer', {'session_id': None}),
            ('qa_engineer', {'session_id': 's1', 'pending': True}),
        ]},
    }
    outcome = recovery.recovery_outcome(previous, set())
    assert any('server-delivered report for s1' in text for text in outcome['remaining_work'])


def test_workflow_public_result_and_child_questions(monkeypatch):
    meta = {
        'state': 'blocked', 'phase': 'done', 'turns': 1, 'deadlineAt': 1900000000,
        'run_id': 'run-1', 'started_at': '2026-01-01T00:00:00+00:00',
        'finished_at': None, 'waiting_for': None,
        'outcome': {'reason': 'user_input_required'}, 'blocked_message': 'Need input',
    }
    saved = {'roleConfig': {'_workflow': meta}, 'messages': []}
    result = workflow_module.public_workflow(saved, include_result=True)
    assert result['result']['inputRunId'] == 'run-1'

    run = workflow_module.WorkflowRun(POLICY, 'task')
    run.meta['childQuestions'] = True
    monkeypatch.setattr(run, 'dependency_stop', lambda: None)
    monkeypatch.setattr(run, 'stop', lambda result, reason: 'stopped')
    assert run.record({'outcome': {'questions': [{'id': 'q1'}]}}, {}) == 'stopped'
    assert run.meta['rootQuestions'] == [{'id': 'q1'}]


def test_session_store_invalid_and_unknown(tmp_path):
    store = SessionStore(tmp_path)
    with pytest.raises(ValueError, match='invalid session ID'):
        store._save('bad', 'agent', [], 'role', {})
    with pytest.raises(ValueError, match='unknown session'):
        store.run_details('a' * 16, 'run-1')


def test_workflow_execution_awaits_child_reports(monkeypatch):
    monkeypatch.setattr(workflow_execution, '_pending_child_reports', lambda checkpoint: True)
    delegation = Mock()
    worker = Mock(get_checkpoint=Mock(return_value='saved-checkpoint'))
    record = SimpleNamespace(worker=worker, messages=['m'])
    obj = SimpleNamespace(
        workflow=SimpleNamespace(meta={'childQuestions': True}, deadline=123),
        delegation=delegation, session_id='s1', stage='start',
    )
    result = workflow_execution._RootExecution._await_child_questions(obj, {}, record, {'pending': True})
    assert result == 'saved-checkpoint'
    assert obj.stage == 'record_result'
    delegation.await_children.assert_called_once_with('s1', worker, ['m'], 123)


def test_message_continuation_validation(monkeypatch, tmp_path):
    server = orchestrator_main.create_server({}, port=0, session_dir=str(tmp_path))
    try:
        handler = server.RequestHandlerClass
        fake_self = SimpleNamespace(_reply=Mock(), server=SimpleNamespace())
        handler._message(fake_self, {'resumeRunId': 'r1'})
        fake_self._reply.assert_called_once_with(
            400, {'error': 'continuation requires sessionId, resumeRunId and optionally answers'})

        saved = {'role': 'parent', 'agent': 'backend_engineer', 'messages': [],
                 'roleConfig': {'_workflow': {'run_id': 'r1', 'outcome': {'reason': 'other'},
                                              'state': 'blocked'}}}
        fake_self = SimpleNamespace(
            _reply=Mock(),
            server=SimpleNamespace(session_lock=lambda sid: nullcontext(),
                                   store=SimpleNamespace(get=lambda sid: saved)))
        monkeypatch.setattr(orchestrator_main, 'can_continue', lambda previous: True)
        handler._message(fake_self, {'sessionId': 'a' * 16, 'resumeRunId': 'r1',
                                     'answers': {'q1': 'a'}})
        fake_self._reply.assert_called_once_with(409, {'error': 'no pending questions for this run'})
    finally:
        server.server_close()


def test_server_workflow_cards_startup_and_shutdown(monkeypatch):
    cards = Mock()
    server = SimpleNamespace(workflow_cards=[cards], route_notifications=None, delegation=None,
                             cron=SimpleNamespace(close=Mock()), server_close=Mock())
    ax_server._close_server_components(server, None, None, None)
    cards.shutdown.assert_called_once()
    cards.server_close.assert_called_once()

    fake_server = SimpleNamespace(
        route_notifications=None, model_routes=Mock(), provider_routes=Mock(), store=Mock(), delegation=None,
        cron=SimpleNamespace(recover_interrupted=Mock(), start=Mock(), close=Mock()),
        worker_managers=[], server_close=Mock(),
    )
    worker_pool = Mock()
    monkeypatch.setattr(ax_server, 'make_server', lambda: fake_server)
    monkeypatch.setattr(ax_server, 'configure_ax_server_tunnel', Mock())
    monkeypatch.setattr(ax_server, 'start_proxy', Mock(return_value=Mock()))
    monkeypatch.setattr(ax_server, 'KubernetesWorkerPool', Mock(return_value=Mock()))
    monkeypatch.setattr(ax_server, 'WorkerPoolController', Mock(return_value=worker_pool))
    monkeypatch.setattr(ax_server, 'AX_CONFIG', {
        'atespace': 'a', 'worker_namespace': 'workers', 'worker_pool_name': 'pool', 'warm_workers': 0, 'max_workers': 1,
        'worker_pool_idle_seconds': 1, 'delegation': {'port': 1}})
    monkeypatch.delenv('POPOT_MODEL_ROUTE_SOCKET', raising=False)
    monkeypatch.setenv('AX_TERMINAL_SOCKET', '/tmp/terminal.sock')
    monkeypatch.setenv('AX_SESSIONS_SOCKET', '/tmp/pr102.sock')
    phoenix_module = __import__('ax_local.api.phoenix', fromlist=['x'])
    monkeypatch.setattr(phoenix_module, 'load_config', lambda: {'enabled': False})

    class FakeCards:
        def __init__(self, path, srv, *, dashboard):
            self.dashboard = dashboard
            self.path, self.server, self.start = path, srv, Mock()
    cards_module = __import__('ax_local.api.workflow_cards', fromlist=['x'])
    monkeypatch.setattr(cards_module, 'WorkflowCards', FakeCards)

    started, pool, proxy, a2a, tracer = ax_server._run_server('ctx', '127.0.0.1', None)
    assert started is fake_server
    terminal, dashboard = fake_server.workflow_cards
    assert (terminal.path, terminal.dashboard) == ('/tmp/terminal.sock', False)
    assert (dashboard.path, dashboard.dashboard) == ('/tmp/pr102.sock', True)
    for endpoint in fake_server.workflow_cards:
        assert endpoint.server is fake_server
        endpoint.start.assert_called_once()
    worker_pool.start.assert_called_once()


def test_a2a_publications_handlers(monkeypatch):
    service = SimpleNamespace(roles=[], store=Mock(), authorized_interventions=Mock(return_value='grant'))
    boundary = a2a_sdk.create_a2a_app(service)
    route = next(route for route in boundary.app.routes if route.path == '/publications')
    handler = route.endpoint
    call = SimpleNamespace(headers={'authorization': 'Bearer token'}, json=Mock())
    call.json = lambda: asyncio.sleep(0, result={'a': 1})

    monkeypatch.setattr(publications_module, 'publication_request',
                        lambda store, grant, payload: (_ for _ in ()).throw(ValueError('bad')))
    response = asyncio.run(handler(call))
    assert response.status_code == 403

    monkeypatch.setattr(publications_module, 'publication_request',
                        lambda store, grant, payload: (_ for _ in ()).throw(OSError('down')))
    response = asyncio.run(handler(call))
    assert response.status_code == 503

    monkeypatch.setattr(publications_module, 'publication_request',
                        lambda store, grant, payload: {'ok': True})
    response = asyncio.run(handler(call))
    assert response.status_code == 200
    assert json.loads(response.body) == {'ok': True}
