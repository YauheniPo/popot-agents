import io
import socket
import ssl
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import pytest

from ax_local.api import network_wait
from ax_local.api import provider_proxy as proxy
from ax_local.api.delegation import Grant, Job, Run
from ax_local.api.workflow_cards import _row
from popot_agents.runtime_config import RUNTIME
from tests.test_workflow_execution import CHECKPOINT, SESSION, execution, report


@pytest.mark.parametrize('error,reachable,offline', [
    (URLError(socket.gaierror()), False, True),
    (ConnectionResetError(), False, True),
    (ConnectionResetError(), True, False),
    (URLError(ssl.SSLError()), False, False),
    (HTTPError('http://fixture', 502, 'gateway', {}, io.BytesIO()), False, False),
])
def test_proxy_only_parks_for_unreachable_provider(error, reachable, offline):
    provider = proxy.Provider('fixture', 'model', 'https://fixture.invalid/v1', None)
    headers = {}
    with patch.object(proxy.request, 'urlopen', side_effect=error), patch.object(
            proxy.socket, 'create_connection', side_effect=None if reachable else OSError) as connect:
        status, _ = proxy.dispatch_request({'token': provider}, '/v1/chat/completions',
            'Bearer token', b'{"model":"model"}', response_headers=headers, network_recovery=True)
    assert status == 502
    assert (headers.get('X-Popot-Network') == 'offline') == offline
    assert 'X-Popot-DNS' not in headers
    if isinstance(error, HTTPError) or isinstance(getattr(error, 'reason', None), ssl.SSLError):
        connect.assert_not_called()
    else:
        connect.assert_called_once_with(('fixture.invalid', 443), timeout=4)


def paused_workflow(mode, tmp_path):
    steps = [({'network_pause': True, 'answer': 'waiting'}, CHECKPOINT), (report('completed'), {})]
    context = execution(mode, tmp_path, steps)
    run = context.job.run
    service = context.service
    run.root_id = SESSION if mode == 'root' else 'c' * 16
    service.grants[SESSION] = SimpleNamespace(run=run, role='planner')
    if mode == 'root':
        run.metadata = context.workflow.meta
        context.delegation = service
        service.workflow = lambda *args, **kwargs: nullcontext(run)
    else:
        context.job.workflow = context.workflow
        service.jobs[SESSION] = context.job
    context.worker.runner = SimpleNamespace(network_probe=Mock(side_effect=[False, True]))
    context.worker.after_turn = Mock()
    return context


@pytest.mark.parametrize('mode', ['root', 'child'])
def test_saves_before_parking_and_resumes_same_turn(mode, tmp_path, monkeypatch):
    context = paused_workflow(mode, tmp_path)
    run = context.job.run
    deadline = context.workflow.deadline
    run.metadata.update(implementationDeadlineAt=500)
    now = [0]
    monkeypatch.setattr(network_wait, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    def advance(seconds):
        saved = context.store.get(SESSION)
        meta = saved['roleConfig']['_workflow' if mode == 'root' else '_ax_delegation']
        assert _row(saved, meta, {})['status'] == 'waiting_for_network'
        assert (meta.get('workflow') or meta)['checkpoint'] == CHECKPOINT
        assert not saved['messages']
        now[0] += seconds

    monkeypatch.setattr(run.lane_condition, 'wait', advance)
    result = context.invoke()
    assert result['outcome']['status'] == 'completed'
    assert context.worker.calls == ['publish once'] * 2
    assert context.workflow.meta['turns'] == 1
    assert context.workflow.deadline == deadline + 15
    assert run.metadata['implementationDeadlineAt'] == 515
    assert run.metadata['networkWaitSeconds'] == 15
    assert not run.network_waiters


def test_expiry_retains_checkpoint_without_another_request(tmp_path):
    context = paused_workflow('root', tmp_path)
    run = context.job.run
    run.metadata['networkWaitSeconds'] = RUNTIME['timeouts']['network_wait_seconds']
    result = context.invoke()
    assert result['outcome']['reason'] == 'network_wait_expired'
    assert context.workflow.meta['checkpoint'] == CHECKPOINT
    context.worker.runner.network_probe.assert_not_called()
    assert len(context.worker.calls) == 1


def test_cancellation_during_wait_never_resumes(tmp_path):
    context = paused_workflow('child', tmp_path)
    run = context.job.run
    context.worker.after_turn.side_effect = run.canceled.set
    with pytest.raises(TimeoutError, match='canceled'):
        context.service.wait_for_network(SESSION, context.worker)
    assert not run.network_waiters
    context.worker.runner.network_probe.assert_not_called()


def test_overlapping_outages_extend_only_affected_jobs_and_credit_root_once(monkeypatch):
    run = Run(100, root_id='root')
    jobs = {sid: Job(sid, {'_ax_delegation': {'parent_session_id': parent, 'deadlineAt': 80}},
                     'task', run, 80) for sid, parent in [('a', 'root'), ('b', 'a'), ('c', 'root')]}
    service = SimpleNamespace(jobs=jobs)
    monkeypatch.setattr(network_wait, 'time', SimpleNamespace(monotonic=Mock(side_effect=[10, 20, 30])))
    jobs['queued'] = Job('queued', {'_ax_delegation': {'parent_session_id': 'root'}},
                         'task', run, 80, waiting_for='dependencies')
    run.network_waiters.add('a')
    network_wait._credit(service, run)
    run.network_waiters.add('b')
    network_wait._credit(service, run)
    run.network_waiters.remove('a')
    network_wait._credit(service, run)
    assert run.deadline == 130
    assert run.metadata['networkWaitSeconds'] == 30
    assert [job.deadline for job in jobs.values()] == [110, 100, 80, 110]


def test_real_proxy_disconnect_and_restore_in_one_ax_turn(tmp_path, monkeypatch):
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from ax_local.api.ax_runner import AxChat
    from popot_agents.worker.pi_session import run_session

    calls = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            content = {'status': 'completed', 'answer': 'Ready', 'evidence': ['verified'],
                       'remaining_work': [], 'errors': []}
            data = json.dumps({'choices': [{'message': {'content': json.dumps(content)}}]}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    context = paused_workflow('root', tmp_path)
    run = context.job.run
    service = context.service
    service.policy['max_calls_per_turn'] = 2
    service.grants[SESSION] = Grant(SESSION, 'planner', SESSION, ('planner',), 'fixture', run=run)
    state = {}

    def send_to_pi(name, payload, **kwargs):
        answer = run_session(payload['message'], {'tools': ['calculate']}, state=state,
                             run_context=payload['run_context'], timeout_seconds=payload['timeout_seconds'])
        return {'answer': answer, 'outcome': state['outcome'], 'checkpoint': dict(state)}

    with ThreadingHTTPServer(('127.0.0.1', 0), Model, bind_and_activate=False) as model:
        # Reserve a port, but refuse connections until AX has saved the pause.
        model.server_bind()
        endpoint = f'http://127.0.0.1:{model.server_port}/v1'
        provider = proxy.Provider('fixture', 'model', endpoint, None)
        gateway = proxy.start_proxy({'fixture': provider}, host='127.0.0.1', port=0)
        base_url = f'http://127.0.0.1:{gateway.server_port}/v1'
        monkeypatch.setenv('HARNESS_BASE_URL', base_url)
        monkeypatch.setenv('HARNESS_MODEL', 'model')
        monkeypatch.setenv('HARNESS_API_KEY_ENV', 'FIXTURE_KEY')
        monkeypatch.setenv('FIXTURE_KEY', 'fixture')
        monkeypatch.setenv('NO_PROXY', '127.0.0.1')
        runner = SimpleNamespace(network_probe=lambda timeout: proxy.provider_reachable(endpoint, timeout),
            model='model', model_parameters={}, base_url=base_url, proxy_token='fixture',
            delegation=service, snapshot_mode='data', remote=send_to_pi)
        chat = AxChat(runner, 'popot-chat-' + SESSION, 60)
        context.record.worker = chat
        started = []

        def restore_provider():
            if started:
                return
            assert not chat._messages
            saved = context.store.get(SESSION)['roleConfig']['_workflow']
            assert saved['checkpoint']['outcome']['reason'] == 'waiting_for_network'
            model.server_activate()
            Thread(target=model.serve_forever, daemon=True).start()
            run.turn_calls = 1
            started.append(True)

        monkeypatch.setattr(chat, 'after_turn', restore_provider)
        try:
            result = context.invoke()
            assert result['outcome']['status'] == 'completed'
            assert len(calls) == 1
            assert len(chat._messages) == 2
            assert run.metadata['turns'] == 1
            assert run.turn_calls == 1
        finally:
            gateway.shutdown()
            gateway.server_close()
            if started:
                model.shutdown()


@pytest.mark.parametrize('name', ['github', 'sonarqube', 'sonarcloud', 'cognee', 'github_api'])
def test_service_wait_uses_trusted_destination(name, tmp_path, monkeypatch):
    context = paused_workflow('root', tmp_path)
    context.worker.steps[0][0]['network_pause'] = name
    monkeypatch.setenv('COGNEE_API_URL', 'http://memory.invalid')
    destinations = {'github': 'https://source.invalid', 'sonarqube': 'http://gateway.invalid',
                    'sonarcloud': 'https://sonarcloud.io', 'cognee': 'http://memory.invalid',
                    'github_api': 'https://api.github.com'}
    context.service.grants[SESSION].config = {'tools': ['pr_readiness'],
        'mcpServers': {key: {'url': destinations[key]} for key in ('github', 'sonarqube', 'cognee')}}
    with patch.object(network_wait, 'reachable', return_value=True) as probe:
        assert context.invoke()['outcome']['status'] == 'completed'
    probe.assert_called_once_with(destinations[name], timeout=4)
    context.worker.runner.network_probe.assert_not_called()


def test_arbitrary_probe_rejected(tmp_path):
    context = paused_workflow('root', tmp_path)
    context.service.grants[SESSION].config = {}
    with pytest.raises(RuntimeError, match='Unconfigured'):
        context.service.wait_for_network(SESSION, context.worker, 'https://untrusted.invalid')
    assert not context.job.run.network_waiters


def test_repeated_setup_expiry_still_allows_resume():
    from popot_agents.orchestrator.recovery import can_continue, continue_run
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.workflow_config import POLICY

    workflow = WorkflowRun(POLICY, 'review')
    for _ in range(3):
        workflow.record(report('blocked', reason='network_wait_expired'), workflow.meta.get('checkpoint', {}))
        assert can_continue(workflow.meta)
        workflow = continue_run(POLICY, workflow.meta, set())


@pytest.mark.parametrize('waiting_for', ['dependencies', 'capacity'])
def test_queue_budget_is_current_between_network_probes(monkeypatch, waiting_for):
    from ax_local.api import delegation

    run = Run(105, root_id='root', network_tick=100, network_waiters={'root'})
    job = Job('queued', {'_ax_delegation': {'parent_session_id': 'root'}}, 'task', run, 105, waiting_for=waiting_for)
    service = delegation.DelegationService({}, {}, {}, Mock(), 'http://fixture')
    service.jobs[job.session_id] = job
    clock = SimpleNamespace(monotonic=lambda: 106)
    monkeypatch.setattr(network_wait, 'time', clock)
    monkeypatch.setattr(delegation, 'time', clock)
    assert service._startup_remaining(job) == 5
    assert service._startup_remaining(job) == 5
    assert run.metadata['networkWaitSeconds'] == 6


@pytest.mark.parametrize('shutdown', ['crash', 'graceful'])
def test_api_restart_during_parked_turn_restores_worker_checkpoint(tmp_path, shutdown):
    from tests.test_automatic_recovery import resume

    context = paused_workflow('root', tmp_path)
    if shutdown == 'crash':
        context.worker.after_turn.side_effect = SystemExit
    else:
        context.worker.after_turn.side_effect = lambda: setattr(context.service, 'closed', True)
    with pytest.raises(SystemExit if shutdown == 'crash' else TimeoutError):
        context.invoke()
    saved = context.store.get(SESSION)['roleConfig']['_workflow']
    assert saved['networkResume']['message'] == 'publish once'
    meta, runner = resume(context.store, SESSION)
    assert meta['run_id'] == saved['run_id']
    assert meta['turns'] == 1
    runner.start_chat.return_value.restore.assert_called_once_with(
        [], checkpoint={**CHECKPOINT, 'run_id': meta['run_id']})
    runner.delegation.wait_for_network.assert_called_once()


def test_network_wait_breaks_when_remaining_reaches_zero(monkeypatch):
    from ax_local.api import network_wait

    run = SimpleNamespace(metadata={'networkWaitSeconds': 0}, network_waiters=set(),
                          root_id='root', canceled=threading.Event(),
                          lane_condition=threading.Condition(), network_tick=0.0,
                          deadline=0, workflow=None)
    job = SimpleNamespace(run=run, canceled=threading.Event(), session_id='session',
                          waiting_for='none', deadline=0, workflow=None,
                          config={'_ax_delegation': {'parent_session_id': 'root', 'deadline': 0}})
    service = SimpleNamespace(lock=threading.Lock(),
                              grants={'session': SimpleNamespace(run=run, config={'tools': [], 'mcpServers': {}})},
                              jobs={'session': job}, closed=False,
                              graph=SimpleNamespace(wait=lambda *args: None))
    worker = SimpleNamespace(runner=SimpleNamespace(network_probe=lambda timeout: False),
                             after_turn=lambda: None)
    monkeypatch.setattr(network_wait, '_remaining', Mock(side_effect=[5, 0]))
    monkeypatch.setattr(network_wait, 'emit_progress', lambda *args, **kwargs: None)
    assert network_wait.wait_for_network(service, 'session', worker) is False
    assert not run.network_waiters
