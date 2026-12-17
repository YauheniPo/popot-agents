"""Focused coverage for refactor and reliability branches introduced by PR 101."""

import asyncio
import importlib.util
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from ax_local.api import provider_proxy
from ax_local.api.ax_runner import AgentRunError, AxChat
from popot_agents import tools
from popot_agents import work_evidence
from popot_agents.orchestrator.workflow import WorkflowRun
from popot_agents.worker import http_harness, mcp_client, pi_harness, session_worker


# ---------------------------------------------------------------------------
# provider_diagnostics / session_api


class _FakeResponse:
    def __init__(self, data, content_type='application/json'):
        self.data = data if isinstance(data, bytes) else data.encode()
        self.headers = {'Content-Type': content_type}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.data if limit < 0 else self.data[:limit]


def _multipart(rows):
    boundary = 'X-PART'
    body = (f'--{boundary}\r\nContent-Type: application/json\r\n\r\n'.encode()
            + json.dumps({'data': rows}).encode()
            + f'\r\n--{boundary}--\r\n'.encode())
    return _FakeResponse(body, f'multipart/mixed; boundary={boundary}')


def test_provider_diagnostics_redirect_classify_and_failure_summary():
    from memory import provider_diagnostics as diagnostics

    request = diagnostics.request.Request('http://example.test')
    redirect = diagnostics._NoRedirect()
    with pytest.raises(diagnostics.error.HTTPError) as raised:
        redirect.redirect_request(request, None, 302, 'Found', {}, 'http://redirect.test')
    assert raised.value.code == 302

    assert diagnostics._classify({'status': 503}, 500) == 'upstream_http_503'
    assert diagnostics._failure_host({'host': 'bad/host'}, {}) is None
    assert diagnostics._failure_role({'role': 'bad role'}) is None

    rows = [
        {'error': 123, 'http': 500},
        {'error': 'not-json', 'http': 500},
        {'error': json.dumps({'status': 503, 'host': 'bad/host'}), 'http': 500, 'role': 'bad role'},
        {'error': json.dumps({'kind': 'suppressed'})},
    ]
    summary = diagnostics.summarize_failures(rows)
    assert {'host': None, 'kind': 'unknown_http_500', 'count': 2, 'roles': []} in summary
    assert {'host': None, 'kind': 'upstream_http_503', 'count': 1, 'roles': []} in summary
    assert len(summary) == 2

    for endpoint in (None, 5, 'ftp://x', 'http://', 'http://u:p@x', 'http://x?q',
                     'http://x#f', 'http://x/path', 'http://bad_host', 'http://x:0'):
        with pytest.raises(ValueError):
            diagnostics._safe_origin({'endpoint': endpoint})
    assert diagnostics._safe_origin({'endpoint': 'http://phoenix.test'}) == 'http://phoenix.test'
    assert diagnostics._safe_origin({'endpoint': 'https://phoenix.test:6006/'}) == 'https://phoenix.test:6006'


def test_provider_diagnostics_projects_trace_failures_and_validates_inputs():
    from memory import provider_diagnostics as diagnostics

    trace = 'c' * 32
    session_id = 'a' * 16
    started = datetime(2026, 1, 2, 3, 4, 5)
    ended = datetime(2026, 1, 2, 3, 5, 5, tzinfo=timezone.utc)

    class Opener:
        def __init__(self, match_rows, error_rows, project_response=None):
            self.match_rows = match_rows
            self.error_rows = error_rows
            self.project_response = project_response or _FakeResponse(
                json.dumps({'data': {'id': 'project-1'}}))
            self.calls = []

        def open(self, call, timeout=None):
            self.calls.append((call, timeout))
            if call.full_url.endswith('/v1/projects/popot-runtime'):
                return self.project_response
            condition = json.loads(call.data)['queries'][0]['filter']['condition']
            if 'popot.agent_session_id' in condition:
                return _multipart(self.match_rows)
            return _multipart(self.error_rows)

    settings = {'x-tracing': {'endpoint': 'http://phoenix.test:6006', 'project': 'popot-runtime'}}
    opener = Opener([{'x_trace': trace}], [
        {'x_role': 'planner', 'x_profile': 'ollama_cloud', 'x_http': 502,
         'x_error': json.dumps({'kind': 'dns_error'})},
        {'x_role': 'reviewer', 'x_profile': 'ollama_cloud', 'x_http': 403,
         'x_error': json.dumps({'status': 403, 'host': 'api.example.test'})},
    ])
    with patch.object(diagnostics, 'TRACING_CONFIG',
                      SimpleNamespace(read_text=lambda: json.dumps(settings), parents=Path(diagnostics.__file__).parents)), \
            patch.object(diagnostics.request, 'build_opener', return_value=opener):
        result = diagnostics.provider_diagnostics(session_id, started, ended, 'secret')

    assert result['trace'] == trace
    assert result['project'] == 'project-1'
    assert result['truncated'] is False
    assert {'host': 'api.example.test', 'kind': 'upstream_http_403', 'count': 1, 'roles': ['reviewer']} in result['failures']
    assert {'host': 'ollama.com', 'kind': 'dns_error', 'count': 1, 'roles': ['planner']} in result['failures']
    assert [timeout for _, timeout in opener.calls] == [8, 20, 20, 8, 8, 8]
    first = json.loads(opener.calls[1][0].data)
    assert first['start_time'].endswith('+00:00')
    assert first['end_time'].endswith('+00:00')
    assert 'a' * 16 in first['queries'][0]['filter']['condition']

    with patch.object(diagnostics, 'TRACING_CONFIG',
                      SimpleNamespace(read_text=lambda: json.dumps(settings), parents=Path(diagnostics.__file__).parents)):
        for args in [('bad', started, ended, 'secret'),
                     (session_id, started, ended, None),
                     ('popot-' + session_id, None, ended, 'secret'),
                     (session_id, started, None, 'secret')]:
            assert diagnostics.provider_diagnostics(*args) == {'trace': None, 'failures': []}

    invalid_settings = {'x-tracing': {'endpoint': 'http://phoenix.test', 'project': 'bad project'}}
    with patch.object(diagnostics, 'TRACING_CONFIG',
                      SimpleNamespace(read_text=lambda: json.dumps(invalid_settings))):
        with pytest.raises(ValueError):
            diagnostics.provider_diagnostics(session_id, started, ended, 'secret')

    for match_rows in ([], [{'x_trace': 'not-a-trace'}]):
        opener = Opener(match_rows, [])
        with patch.object(diagnostics, 'TRACING_CONFIG',
                          SimpleNamespace(read_text=lambda: json.dumps(settings), parents=Path(diagnostics.__file__).parents)), \
                patch.object(diagnostics.request, 'build_opener', return_value=opener):
            assert diagnostics.provider_diagnostics(session_id, started, ended, 'secret') == {
                'trace': None, 'failures': []}

    oversized = Opener([{'x_trace': trace}], [])
    oversized.project_response = _FakeResponse(b'x' * (4 * 1024 * 1024 + 1))
    oversized.open = lambda call, timeout=None: _FakeResponse(b'x' * (4 * 1024 * 1024 + 1))
    with patch.object(diagnostics, 'TRACING_CONFIG',
                      SimpleNamespace(read_text=lambda: json.dumps(settings), parents=Path(diagnostics.__file__).parents)), \
            patch.object(diagnostics.request, 'build_opener', return_value=oversized):
        with pytest.raises(ValueError, match='size limit'):
            diagnostics.provider_diagnostics(session_id, started, ended, 'secret')


@contextmanager
def _session_api_env():
    class HTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    app = SimpleNamespace(post=lambda _path: lambda handler: handler,
                          get=lambda _path: lambda handler: handler)
    manager = SimpleNamespace(add_agent_trace_step=AsyncMock())
    deps = {
        'get_datasets_by_name': AsyncMock(return_value=[]),
        'create_authorized_dataset': AsyncMock(return_value=SimpleNamespace(id='dataset-id')),
        'ensure_and_touch_session': AsyncMock(),
        'get_session_manager': Mock(return_value=manager),
        'accumulate_usage': AsyncMock(),
        'get_session_row': AsyncMock(return_value=None),
        'mark_ended': AsyncMock(),
        'manager': manager,
        'HTTPException': HTTPException,
        'provider_diagnostics': Mock(return_value={'trace': None, 'failures': []}),
    }
    dependencies = {
        'fastapi': {'Depends': lambda dependency: dependency, 'HTTPException': HTTPException,
                    'BackgroundTasks': Mock},
        'pydantic': {'BaseModel': type('BaseModel', (), {}),
                     'ConfigDict': lambda **kwargs: kwargs,
                     'Field': lambda default=None, **kwargs: default},
        'cognee.api.client': {'app': app},
        'cognee.infrastructure.session.get_session_manager':
            {'get_session_manager': deps['get_session_manager']},
        'cognee.modules.data.methods':
            {'get_datasets_by_name': deps['get_datasets_by_name'],
             'create_authorized_dataset': deps['create_authorized_dataset']},
        'cognee.modules.session_lifecycle.metrics':
            {'SessionStatus': lambda value: value,
             'accumulate_usage': deps['accumulate_usage'],
             'ensure_and_touch_session': deps['ensure_and_touch_session'],
             'get_session_row': deps['get_session_row'],
             'mark_ended': deps['mark_ended']},
        'cognee.modules.users.methods': {'get_authenticated_user': lambda: None},
        'cognee.modules.users.models': {'User': type('User', (), {})},
        'provider_diagnostics': {'provider_diagnostics': deps['provider_diagnostics']},
    }
    from memory import feedback
    modules = {'feedback': feedback}
    for name, attributes in dependencies.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        modules[name] = module
    path = Path(__file__).resolve().parents[1] / 'memory' / 'session_api.py'
    spec = importlib.util.spec_from_file_location('_pr101_session_api', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
        yield module, deps


def _session_payload(**overrides):
    tool = SimpleNamespace(name='memory.capture', status='error', output_chars=3,
                           recall_outcome='warming_up', chunks=1,
                           error_type='TimeoutError', phase='save')
    values = dict(session_id='popot-test-123', dataset_name='github-owner-repo',
                  role='agent', status='completed', tools=[tool], model='', tokens_in=1,
                  tokens_out=2, cost_usd=0, cost_reported=False, memories_saved=1,
                  outcome='completed', reason='', errors=[])
    values.update(overrides)
    return SimpleNamespace(**values)


def test_session_api_tool_details_memory_degradation_and_completed_session():
    with _session_api_env() as (module, deps):
        user = SimpleNamespace(id='user-id', email='default_user@example.com')
        payload = _session_payload()
        result = asyncio.run(module.session_event(payload, Mock(), user))
        assert result == {'status': 'completed', 'session_id': 'popot-test-123'}
        calls = deps['manager'].add_agent_trace_step.await_args_list
        tools_trace = next(call for call in calls
                           if call.kwargs['origin_function'] == 'popot.tools')
        step = tools_trace.kwargs['method_return_value']['tool_batches'][0][0]
        assert step['error_type'] == 'TimeoutError'
        assert step['phase'] == 'save'
        lifecycle = next(call for call in calls
                         if call.kwargs['origin_function'] == 'popot.agent.completed')
        assert lifecycle.kwargs['method_return_value']['memory_status'] == 'degraded'

        deps['manager'].add_agent_trace_step.reset_mock()
        deps['get_session_row'].return_value = SimpleNamespace(status='completed')
        early = asyncio.run(module.session_event(payload, Mock(), user))
        assert early == {'status': 'completed', 'session_id': 'popot-test-123'}
        deps['manager'].add_agent_trace_step.assert_not_awaited()


def test_session_api_provider_diagnostics_endpoint_guards_and_fallbacks():
    session_id = 'popot-' + 'a' * 16 + '-' + 'b' * 16
    with _session_api_env() as (module, deps):
        user = SimpleNamespace(id='user-id', email='other@example.com')
        call = module.session_provider_diagnostics(session_id, user)
        with pytest.raises(deps['HTTPException']) as denied:
            asyncio.run(call)
        assert denied.value.status_code == 404

        user = SimpleNamespace(id='user-id', email='default_user@example.com')
        deps['get_session_row'].return_value = None
        call = module.session_provider_diagnostics(session_id, user)
        with pytest.raises(deps['HTTPException']) as missing:
            asyncio.run(call)
        assert missing.value.status_code == 404

        row = SimpleNamespace(started_at='start', ended_at=None, last_activity_at='last')
        deps['get_session_row'].return_value = row
        with patch.object(module.asyncio, 'to_thread',
                          new=AsyncMock(return_value={'trace': 'c' * 32, 'failures': []})) as to_thread:
            body = asyncio.run(module.session_provider_diagnostics(session_id, user))
        assert body == {'trace': 'c' * 32, 'failures': []}
        assert to_thread.await_args.args[:4] == (
            deps['provider_diagnostics'], 'a' * 16, 'start', 'last')

        with patch.object(module.asyncio, 'to_thread', new=AsyncMock(side_effect=OSError('down'))):
            call = module.session_provider_diagnostics(session_id, user)
            with pytest.raises(deps['HTTPException']) as unavailable:
                asyncio.run(call)
        assert unavailable.value.status_code == 503


# ---------------------------------------------------------------------------
# mcp_client / pi_harness


def test_mcp_discovery_helpers_cover_error_chains_and_transport_guards():
    state = {'stage': 'https'}
    token = mcp_client._discovery_state.set(state)
    try:
        asyncio.run(mcp_client._response_received(None))
    finally:
        mcp_client._discovery_state.reset(token)
    assert state['stage'] == 'initialize'

    assert mcp_client._immediate_reason(mcp_client.CatalogMismatch('x')) == 'catalog_mismatch'
    assert mcp_client._immediate_reason(socket.gaierror()) == 'dns_error'
    assert mcp_client._immediate_reason(ssl.SSLError()) == 'tls_error'

    cause = ValueError('root')
    wrapper = RuntimeError('wrapper')
    wrapper.__cause__ = cause
    assert mcp_client._discovery_reason(wrapper, 'initialize') == 'discovery_error'
    cycle = ValueError('cycle')
    cycle.__cause__ = cycle
    assert mcp_client._discovery_reason(cycle, 'initialize') == 'discovery_error'

    class Client:
        def __init__(self, streams):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[], next_cursor=None)

    mcp_module = ModuleType('mcp')
    mcp_module.Client = Client
    with patch.dict(sys.modules, {'mcp': mcp_module}):
        with pytest.raises(mcp_client.CatalogMismatch, match='missing'):
            asyncio.run(mcp_client._discover_one('alias', {'tools': ['missing']}))

    result = asyncio.run(mcp_client.probe_github({'url': 'http://example.test/mcp'}))
    assert result['ok'] is False
    assert result['reason'] == 'discovery_error'


def test_pi_harness_transport_error_paths_and_process_lifecycle():
    class Stream:
        def __init__(self, line=None, error=None):
            self.line = line
            self.error = error

        def readline(self, limit):
            if self.error:
                raise self.error
            return self.line

    no_newline = Stream(b'no newline')
    with pytest.raises(pi_harness._BridgeError):
        pi_harness._read(no_newline)
    closed_stream = Stream(error=OSError('closed'))
    with pytest.raises(pi_harness._BridgeError):
        pi_harness._read(closed_stream)
    invalid_json = Stream(b'not-json\n')
    with pytest.raises(pi_harness._BridgeError):
        pi_harness._read(invalid_json)

    connection = Mock()
    connection.sendall.side_effect = OSError('broken')
    with pytest.raises(pi_harness._BridgeError):
        pi_harness._send(connection, {'ready': True})

    def done():
        return 'done'
        yield None

    # Drive the StopIteration branch where the final notification also fails.
    result, complete = pi_harness._next_step(
        done(), None, Mock(sendall=Mock(side_effect=OSError('closed'))))
    assert result == 'done'
    assert complete is True

    with pytest.raises(pi_harness._BridgeError):
        pi_harness._advance('bogus', None, 0, Mock())

    class StreamContext:
        def __init__(self, data):
            self.data = io.BytesIO(data)

        def __enter__(self):
            return self.data

        def __exit__(self, *args):
            return False

    class Connection:
        def settimeout(self, timeout):
            pass

        def makefile(self, mode):
            return StreamContext(b'"model"\n')

    empty_iterator = iter([])
    empty_connection = Connection()
    drive_deadline = time.monotonic() + 10
    with pytest.raises(pi_harness._BridgeError, match='out of order'):
        pi_harness._drive(empty_iterator, None, empty_connection, drive_deadline)

    def interrupted(message):
        return message

    def step():
        yield pi_harness.ModelRequest(interrupted)

    def empty_steps():
        if False:
            yield None
        return 'done'

    assert pi_harness.run_pi(empty_steps(), time.monotonic() + 10) == 'done'

    with patch.object(pi_harness.shutil, 'which', return_value=None):
        message = pi_harness.run_pi(step(), time.monotonic() + 10)
    assert 'Node.js' in message

    with patch.object(pi_harness.shutil, 'which', return_value='/usr/bin/node'), \
            patch.object(pi_harness.subprocess, 'Popen', side_effect=OSError('exec')):
        message = pi_harness.run_pi(step(), time.monotonic() + 10)
    assert 'could not start' in message

    process = Mock()
    process.wait.side_effect = [subprocess.TimeoutExpired('node', 1), None]
    child = MagicMock()
    connection = MagicMock()
    with patch.object(pi_harness.shutil, 'which', return_value='/usr/bin/node'), \
            patch.object(pi_harness.socket, 'socketpair', return_value=(connection, child)), \
            patch.object(pi_harness.subprocess, 'Popen', return_value=process), \
            patch.object(pi_harness, '_drive', return_value='answer'):
        assert pi_harness.run_pi(step(), time.monotonic() + 10) == 'answer'
    process.kill.assert_called_once()
    assert process.wait.call_count == 2


# ---------------------------------------------------------------------------
# tools / work_evidence / workflow


def test_pr_tree_digest_and_checkout_guard_paths(tmp_path):
    assert tools.pr_tree_digest('source', 0) is None

    with patch.object(tools, '_run_command', side_effect=OSError('no shell')), \
            patch.object(tools, 'trace_event') as trace:
        assert tools.pr_tree_digest('source', 5) is None
    trace.assert_called_with('pr_tree_unavailable', reason='OSError')

    with patch.object(tools, '_run_command', return_value='exit_code=0\nnot-a-sha'), \
            patch.object(tools, 'trace_event') as trace:
        assert tools.pr_tree_digest('source', 5) is None
    trace.assert_called_with('pr_tree_unavailable', reason='git_failed')

    for repository, number in (('bad repo', 1), ('owner/.', 1), ('owner/..', 1),
                               ('owner/repo', 0), ('owner/repo', '1')):
        with pytest.raises(tools.ToolInputError):
            tools._validate_pr_target(repository, number, None)
    with pytest.raises(tools.ToolInputError):
        tools._validate_pr_target('owner/repo', 1, 'short')

    missing_tree = tmp_path / 'missing'
    expired_deadline = time.monotonic() - 1
    with pytest.raises(tools.ToolExecutionError, match='timed out'):
        tools._prepare_pr_tree(missing_tree, 'file:///repo', 'refs/pull/1/head',
                               None, expired_deadline, False)

    unverified_tree = tmp_path / 'missing2'
    verify_deadline = time.monotonic() + 10
    with patch.object(tools, '_run_command', side_effect=[
            'exit_code=0\n', 'exit_code=0\n', 'exit_code=0\n', 'exit_code=0\ninvalid']) as command:
        with pytest.raises(tools.ToolExecutionError, match='Could not verify'):
            tools._prepare_pr_tree(unverified_tree, 'file:///repo', 'refs/pull/1/head',
                                   None, verify_deadline, False)
    assert command.call_count == 4

    head, base, checkout = 'a' * 40, 'b' * 40, 'd' * 40

    def git_results(call, timeout=None, cwd=None):
        args = call[1:]
        if 'fetch' in args:
            return 'exit_code=0\n'
        if 'merge-base' in args:
            return 'exit_code=1\n'
        if 'symbolic-ref' in args or 'status' in args:
            return 'exit_code=0\n'
        if 'checkout' in args:
            return 'exit_code=0\n'
        if args[:1] == ['rev-parse']:
            if 'refs/ax/pr-head' in args:
                return 'exit_code=0\n' + base
            if tools.CLONE_BASE_REF in args:
                return 'exit_code=0\n' + head
            if args[-1] == 'HEAD':
                return 'exit_code=0\n' + checkout
        raise AssertionError(call)

    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    checkout_deadline = time.monotonic() + 10
    with patch.object(tools, '_checkout_head', return_value=head), \
            patch.object(tools, '_run_command', side_effect=git_results):
        with pytest.raises(tools.ToolExecutionError, match='Checkout HEAD'):
            tools._prepare_pr_tree(worktree, 'file:///repo', 'refs/pull/1/head',
                                   None, checkout_deadline, True)


def test_work_evidence_progress_variants_and_sonar_total_fallback():
    receipts = [
        {'kind': 'revision', 'revision': 'a' * 40, 'source': 'tool_result'},
        {'kind': 'checks', 'status': 'passed', 'summary': '3 passed in 12.5s',
         'commandSha256': 'cmd', 'source': 'tool_result'},
        {'kind': 'commit', 'outputSha256': 'out', 'source': 'tool_result'},
        {'kind': 'publication', 'outputSha256': 'out2', 'source': 'tool_result'},
        {'kind': 'not-a-kind', 'source': 'tool_result'},
        {'kind': 'checks', 'source': 'tool_result', 'outcomeUnknown': True},
        {'kind': 'checks', 'source': 'other'},
    ]
    keys = work_evidence.pr_progress_keys(receipts)
    assert len(keys) == 4
    checks = work_evidence._progress_value(receipts[1])
    assert checks[5].endswith('<duration>')
    assert checks[-1] == 'cmd'
    assert work_evidence._progress_value({'kind': 'not-a-kind'}) is None

    output = json.dumps({'issues': [], 'paging': {'total': 'unknown'}})
    receipt = work_evidence.observe_tool_result(
        'mcp__sonarqube__search_sonar_issues_in_projects', {}, output, 'poll')
    assert receipt['summary'].startswith('Sonar issues: total=0,')


def test_workflow_record_persists_checkpoint_when_dependency_stopped():
    policy = {'total_seconds': 60, 'max_turns': 3, 'verification_reserve_seconds': 0}
    run = WorkflowRun(policy, 'task')
    run.meta['providerDnsBlock'] = 'child'
    checkpoint = {'messages': [{'role': 'user', 'content': 'hi'}]}
    stopped = run.record({'answer': 'partial', 'outcome': {'status': 'completed'}}, checkpoint)
    assert stopped['outcome']['status'] == 'blocked'
    assert run.meta['checkpoint'] == checkpoint

    run = WorkflowRun(policy, 'task')
    run.meta['providerDnsBlock'] = 'child'
    stopped = run.record({'answer': 'partial', 'outcome': {'status': 'completed'}}, None)
    assert stopped['outcome']['status'] == 'blocked'
    assert 'checkpoint' not in run.meta


# ---------------------------------------------------------------------------
# ax_runner / provider_proxy


def test_ax_chat_probe_github_validates_boolean_result():
    runner = SimpleNamespace(remote=Mock(return_value={'ok': True}))
    chat = AxChat(runner, 'popot-chat-' + 'a' * 16, 12)
    assert chat.probe_github() == {'ok': True}
    runner.remote.assert_called_once_with(chat.container_name, {'action': 'probe_github'}, timeout=30)
    runner.remote.return_value = {'ok': 'yes'}
    with pytest.raises(AgentRunError, match='no result'):
        chat.probe_github()


def test_provider_dns_budget_observer_prune_and_wait_timeout():
    now = [0.0]
    budget = provider_proxy.ProviderDnsBudget(clock=lambda: now[0])
    key = ('root', 'run', 'provider.test')
    budget.states[key] = provider_proxy._DnsState(blocked=True, last_used=0)
    events = []
    headers = {}
    status, _ = budget.dispatch(key, headers=headers, observer=events.append,
                                send=lambda: pytest.fail('blocked state must not send'))
    assert status == 502
    assert events == [{'kind': 'suppressed', 'stage': 'dns_budget'}]

    now[0] = provider_proxy.RUNTIME['workflow']['total_seconds'] + 1
    old_key = ('old', 'run', 'provider.test')
    budget.states[old_key] = provider_proxy._DnsState(last_used=0)
    new_key = ('new', 'run', 'provider.test')
    status, _ = budget.dispatch(new_key, headers={}, observer=None,
                                send=lambda: (200, b'ok'))
    assert status == 200
    assert old_key not in budget.states

    now[0] = 0.0
    budget = provider_proxy.ProviderDnsBudget(clock=lambda: now[0])
    budget.states[key] = provider_proxy._DnsState(active=3, last_used=0)
    headers = {}
    with patch.dict(provider_proxy.RUNTIME['timeouts'], {'model_request_seconds': 0.001}):
        status, _ = budget.dispatch(key, headers=headers, observer=None,
                                    send=lambda: pytest.fail('waiting state must not send'))
    assert status == 503
    assert headers['X-Popot-DNS'] == 'waiting'


# ---------------------------------------------------------------------------
# http_harness helpers / session_worker helpers


def test_memory_summary_failure_and_deadline_helpers():
    try:
        raise ValueError('permanent')
    except ValueError as exc:
        with pytest.raises(ValueError):
            http_harness._memory_summary_failure(exc)
    summary_client = Mock()
    summary_deadline = time.monotonic() - 1
    with pytest.raises(TimeoutError, match='deadline'):
        http_harness._request_memory_summary(
            summary_client, 'model', 'dataset', 'attempt', summary_deadline)


def test_http_harness_rejects_unexpected_pi_scheduling_without_use_pi():
    def steps():
        yield 'unexpected'
        return 'done'

    memory = SimpleNamespace(start_session=Mock(), finish_session=Mock(),
                             run_complete=False, outcome=None)
    with patch.object(http_harness, 'TurnMemory', return_value=memory), \
            patch.object(http_harness, '_run_http', return_value=steps()):
        with pytest.raises(RuntimeError, match='unexpectedly requested Pi scheduling'):
            http_harness.run_http('task', {'tools': []}, timeout_seconds=http_harness.RUNTIME['timeouts']['min_turn_seconds'] + 1)
    memory.finish_session.assert_called_once_with(False)


def test_session_worker_direct_protocol_and_result_helpers():
    with pytest.raises(ValueError, match='JSON object'):
        session_worker._read_payload(io.BytesIO(b'[]\n'))

    with patch.object(session_worker, 'run_http', return_value='ok') as model:
        session = session_worker._WorkerSession({'instructions': 'base'}, {}, use_pi=True)
        assert session._answer([{'role': 'user', 'content': 'hi'}]) == 'ok'
    assert model.call_args.kwargs['use_pi'] is True

    handler = SimpleNamespace(session=SimpleNamespace(
        role_config={'mcpServers': {'github': {'url': 'https://example.test/mcp'}}}))
    with patch.object(session_worker, 'probe_github', new=AsyncMock(return_value={'ok': True})):
        assert session_worker._SessionHandler._dispatch(handler, {'action': 'probe_github'}, {}) == {'ok': True}

    assert session_worker._SessionHandler._dispatch(handler, {'action': 'nope'}, {}) == {
        'error': 'unknown action'}

    writer = Mock()
    writer.write.side_effect = OSError('disconnected')
    broken = SimpleNamespace(wfile=writer)
    session_worker._SessionHandler._notify(broken, {'event': 'test'})

    with pytest.raises(ValueError, match='invalid harness checkpoint'):
        session_worker._SessionHandler._restore(
            SimpleNamespace(session=SimpleNamespace()), {'checkpoint': []})

    with patch.dict(os.environ, {'HARNESS_ROLE_JSON': '{"agent":"test","instructions":"","tools":[]}'}), \
            patch.object(session_worker.socketserver, 'UnixStreamServer') as server_class, \
            patch.object(session_worker, '_trace') as trace:
        server = server_class.return_value.__enter__.return_value
        server.serve_forever.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            session_worker.serve(use_pi=True)
        assert trace.call_args.kwargs['session_mode'] == 'pi'
