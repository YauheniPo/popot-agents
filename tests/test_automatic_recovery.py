"""Recreate the API around durable work without repeating an uncertain send."""

from contextlib import nullcontext
import threading
import time
from unittest.mock import Mock

import pytest

from popot_agents.orchestrator.main import create_server
from popot_agents.orchestrator.session_store import SessionStore
from popot_agents.orchestrator.workflow import WorkflowRun, recoverable_phase
from popot_agents.runtime_config import RUNTIME
from tests.test_workflow import POLICY, result


def resume(store, sid):
    finished = threading.Event()
    runner = Mock()
    runner.delegation.workflow.return_value = nullcontext()
    runner.delegation.wait_for_network.return_value = True
    runner.delegation.implementation_remaining.return_value = None
    chat = runner.start_chat.return_value
    chat.container_name = 'worker'
    chat.workspace_path = None
    chat.idle_timeout_seconds = 0
    chat.get_checkpoint.return_value = {}

    def send(message, **kwargs):
        finished.set()
        return result('completed')

    chat.send.side_effect = send
    server = create_server({'fixture': runner}, roles={'planner': {'agent': 'fixture'}},
                           host='127.0.0.1', port=0, store=store, workflow_policy=POLICY)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
    thread.start()
    try:
        assert finished.wait(2)
        with server.session_lock(sid):
            meta = store.get(sid)['roleConfig']['_workflow']
        assert meta['state'] == 'completed'
        server._workflow_recover_at = 0
        server.workflow_recovery()
        chat.send.assert_called_once()
        return meta, runner
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize('phase', ['queued', 'waiting_for_network'])
def test_recovery_keeps_run_authority_and_turn_budget(tmp_path, phase):
    store = SessionStore(tmp_path)
    sid = 'a' * 16
    flow = WorkflowRun(POLICY, 'review only')
    deadline = flow.meta['deadlineAt']
    flow.meta.update(phase=phase)
    if phase == 'waiting_for_network':
        flow.meta.update(turns=4, waiting_for='network', checkpoint={
            'run_id': flow.meta['run_id'], 'messages': [{'role': 'user', 'content': 'review only'}],
            'network_pause': {'round': 3}, 'outcome': {'reason': 'waiting_for_network'}},
            networkResume={'message': 'continue review', 'dependency': True, 'spent': 30,
                           'pausedAt': time.time() - 12})
    store.save(sid, 'fixture', [], 'planner', {'agent': 'fixture', '_workflow': flow.meta})
    meta, runner = resume(store, sid)
    assert meta['run_id'] == flow.meta['run_id']
    assert meta['authorization'] == ['review only']
    assert 'networkResume' not in meta
    call = runner.start_chat.return_value.send.call_args
    if phase == 'queued':
        assert call.args == ('review only',)
        assert meta['turns'] == 1
        assert meta['deadlineAt'] == deadline
    else:
        runner.delegation.wait_for_network.assert_called_once()
        assert call.args == ('continue review',)
        assert meta['turns'] == 4
        assert call.kwargs['timeout_seconds'] <= POLICY['turn_seconds'] - 30
        assert 12 <= meta['networkWaitSeconds'] < 18
        assert meta['deadlineAt'] == pytest.approx(deadline + meta['networkWaitSeconds'], abs=.01, rel=0)


def test_downtime_cannot_extend_network_budget_indefinitely():
    flow = WorkflowRun(POLICY, 'review')
    deadline = flow.meta['deadlineAt']
    limit = RUNTIME['timeouts']['network_wait_seconds']
    flow.meta.update(phase='waiting_for_network', networkWaitSeconds=limit - 2,
                     networkResume={'pausedAt': time.time() - 500, 'spent': 1, 'dependency': True, 'message': 'review'})
    restored = WorkflowRun(POLICY, '', flow.meta)
    assert restored.meta['deadlineAt'] == deadline + 2
    assert restored.meta['networkWaitSeconds'] == limit


def test_invalid_or_unrelated_pause_is_not_replayed():
    flow = WorkflowRun(POLICY, 'review')
    pause = {'message': 'review', 'dependency': True, 'spent': 1}
    flow.meta.update(phase='waiting_for_network', networkResume=pause, checkpoint={})
    assert not recoverable_phase(WorkflowRun(POLICY, '', flow.meta).meta)
    pause['pausedAt'] = time.time()
    assert recoverable_phase(flow.meta)
    flow.meta['checkpoint'] = {'run_id': 'other', 'network_pause': {'round': 1}}
    assert not recoverable_phase(flow.meta)
    flow.stop({}, 'workflow_interrupted_execution')
    assert 'networkResume' not in flow.meta


def test_stale_recovery_request_cannot_execute_a_replacement_run(tmp_path):
    store = SessionStore(tmp_path)
    sid = 'b' * 16
    runner = Mock()

    def queue(message):
        flow = WorkflowRun(POLICY, message)
        flow.meta.update(phase='queued')
        store.save(sid, 'fixture', [], 'planner', {'agent': 'fixture', '_workflow': flow.meta})
        return flow.meta['run_id']

    server = create_server({'fixture': runner}, roles={'planner': {'agent': 'fixture'}},
                           host='127.0.0.1', port=0, store=store, workflow_policy=POLICY)
    queue('first request')
    # The loopback request can only be handled after serve_forever starts.
    server.workflow_recovery()
    pending, = server._workflow_threads
    current = queue('replacement request')
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
    thread.start()
    try:
        pending.join(timeout=3)
        assert not pending.is_alive()
        runner.start_chat.assert_not_called()
        meta = store.get(sid)['roleConfig']['_workflow']
        assert meta['run_id'] == current
        assert meta['phase'] == 'queued'
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_pending_child_is_not_an_unchanged_reconciliation_failure():
    from popot_agents.orchestrator.recovery import _rejected_revisions

    checkpoint = {'failed_delegations': [('task', {'pending': True, 'session_id': 'child'})]}
    assert _rejected_revisions(checkpoint) is None
