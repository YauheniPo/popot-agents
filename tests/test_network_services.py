"""Network recovery for remote read tools in persistent sessions."""
import json
from unittest.mock import patch

import pytest

from popot_agents.worker import mcp_client
from tests import test_agent_reliability


@pytest.mark.parametrize('alias,native', [
    ('github', 'get_commit'),
    ('sonarqube', 'get_project_quality_gate_status'),
    ('cognee', 'memory_status'),
])
def test_read_resumes_once_without_replaying_prior_call(alias, native):
    harness = test_agent_reliability.AgentReliabilityTests()
    name = f'mcp__{alias}__{native}'
    schema = {'server': alias, 'native_name': native, 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    request = {'tool_calls': [{'id': key, 'function': {'name': name, 'arguments': json.dumps({'key': key})}}
                              for key in ('first', 'second', 'last')]}
    kwargs = {'role': {'tools': [], 'mcpServers': {alias: {'url': 'https://fixture.invalid/mcp'}}},
              'run_context': {'network_recovery': True, 'run_id': 'same'}}
    if alias == 'cognee':
        from tests.test_turn_memory import ENV
        kwargs['env'] = ENV
        kwargs['role']['memory_project'] = 'synthetic'
    with patch('popot_agents.worker.turn_memory.CogneeMemory') as memory, \
         patch.object(mcp_client, 'discover_tools', return_value={name: schema}), \
         patch.object(mcp_client, 'call_tool', side_effect=[
             'first result', mcp_client.MCPTransportError('broken'), 'second result']) as invoke, \
         patch('socket.create_connection', side_effect=OSError):
        memory.return_value.recall.return_value = []
        _, state, _ = harness.run_sequence([request, harness.result()], **kwargs)
        assert state['outcome']['reason'] == 'waiting_for_network'
        assert state['network_pause']['service'] == alias
        _, state, bodies = harness.run_sequence([harness.result()], state=state, **kwargs)
    assert [call.args[2]['key'] for call in invoke.call_args_list] == ['first', 'second', 'second']
    results = [m['content'] for m in bodies[0]['messages'] if m['role'] == 'tool']
    assert results[:2] == ['first result', 'second result']
    assert json.loads(results[2])['executed'] is False
    assert 'network_pause' not in state


def test_repeated_read_outage_preserves_checkout_guard_before_retry():
    harness = test_agent_reliability.AgentReliabilityTests()
    name = 'mcp__github__get_commit'
    schema = {'server': 'github', 'native_name': 'get_commit', 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    requirements = {'repository': 'owner/repo', 'pullRequest': 1, 'repair': True,
                    'coverage_scope': 'patch', 'minimum_coverage': 100, 'issues': True}
    call = {'id': 'read', 'type': 'function', 'function': {'name': name, 'arguments': '{}'}}
    state = {'run_id': 'same', 'auto_pr_checkout': True, 'pr_tree': 'original',
             'messages': [{'role': 'user', 'content': 'Check PR'},
                          {'role': 'assistant', 'tool_calls': [call]},
                          {'role': 'tool', 'tool_call_id': 'read', 'content': 'offline'}],
             'outcome': {'status': 'partial', 'reason': 'waiting_for_network'},
             'network_pause': {'round': 2, 'directory': 'checkout', 'retry_read': 'read',
                               'service': 'github', 'requirements': requirements, 'artifact_requirements': {}}}
    kwargs = {'role': {'tools': [], 'mcpServers': {'github': {'url': 'https://fixture.invalid/mcp'}}},
              'run_context': {'network_recovery': True, 'run_id': 'same', 'pr_requirements': requirements}}
    with patch.object(mcp_client, 'discover_tools', return_value={name: schema}), \
         patch.object(mcp_client, 'call_tool', side_effect=mcp_client.MCPTransportError('broken')) as invoke, \
         patch('socket.create_connection', side_effect=OSError), \
         patch('popot_agents.tools.pr_tree_digest', side_effect=['original', 'changed']):
        _, state, _ = harness.run_sequence([], state=state, **kwargs)
        assert state['outcome']['reason'] == 'waiting_for_network'
        assert state['network_pause']['directory'] == 'checkout'
        assert state['pr_tree'] == 'original'
        _, state, bodies = harness.run_sequence([], state=state, **kwargs)
    assert state['outcome']['reason'] == 'workspace_changed_during_network_wait'
    assert not bodies
    invoke.assert_called_once()


@pytest.mark.parametrize('alias', ['github', 'sonarqube'])
def test_discovery_can_park_before_model(alias):
    config = {alias: {'url': 'https://fixture.invalid/mcp', 'optional': alias == 'sonarqube'}}
    with patch.object(mcp_client, '_discover_with_retry', side_effect=ConnectionRefusedError), \
         patch('socket.create_connection', side_effect=OSError), \
         pytest.raises(mcp_client.NetworkSetupUnavailable) as caught:
        mcp_client.discover_tools(config, network_recovery=True)
    assert caught.value.args == (alias,)


def test_sonar_remote_outage_while_gateway_is_up():
    servers = {'sonarqube': {'url': 'http://localhost:9000'}}
    with patch.object(mcp_client, 'reachable', side_effect=[True, False]) as check:
        assert mcp_client.offline_service('sonarqube', servers, mcp_client.MCPTransportError()) == 'sonarcloud'
    assert [c.args[0] for c in check.call_args_list] == ['http://localhost:9000', 'https://sonarcloud.io']


def test_tool_errors_and_writes_are_not_replayed():
    import ssl

    servers = {'github': {'url': 'https://fixture.invalid/mcp'}}
    with patch.object(mcp_client, 'reachable') as probe:
        for error in (mcp_client.MCPToolError('invalid'), ssl.SSLError(), ValueError(), mcp_client.CatalogMismatch()):
            assert mcp_client.offline_service('github', servers, error) is None
        probe.assert_not_called()
    for alias, native in [('github', 'create_pull_request'), ('github', 'unknown'), ('cognee', 'remember')]:
        assert not mcp_client.resumable_read({'server': alias, 'native_name': native})


@pytest.mark.parametrize('method', ['start_session', 'context'])
def test_memory_parks_only_for_confirmed_unreachable_api(method):
    from unittest.mock import Mock
    from popot_agents.worker import turn_memory
    from tests.test_turn_memory import ROLE, ENV, TASK
    import os

    client = Mock(api_url='http://memory.invalid')
    operation = client.session_event if method == 'start_session' else client.recall
    operation.side_effect = turn_memory.MemoryConnectionError()
    with patch.dict(os.environ, ENV):
        memory = turn_memory.TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
    memory.network_recovery = True
    args = () if method == 'start_session' else (100,)
    with patch.object(turn_memory, 'reachable', side_effect=[False, True]):
        with pytest.raises(mcp_client.NetworkSetupUnavailable, match='cognee'):
            getattr(memory, method)(*args)
        getattr(memory, method)(*args)
    assert not memory.enabled
    client.remember.assert_not_called()


@pytest.mark.parametrize('host,service', [('api.github.com', 'github_api'), ('sonarcloud.io', 'sonarcloud')])
def test_direct_assessment_propagates_outage_instead_of_unknown(host, service, monkeypatch):
    from popot_agents import pr_readiness as pr

    monkeypatch.setenv('AX_NETWORK_WAIT', '1')
    with patch.object(pr, 'HTTPSConnection') as conn, patch.object(pr, 'reachable', return_value=False):
        conn.return_value.request.side_effect = ConnectionResetError
        with pytest.raises(pr.OfflineRead, match=service):
            pr.criterion(lambda: pr.api(host, '/'), bool)
        conn.return_value.close.assert_called_once()


def test_http_read_error_during_discovery_requires_a_failed_probe():
    from httpx2 import ReadError

    servers = {'github': {'url': 'https://fixture.invalid/mcp'}}
    with patch.object(mcp_client, 'reachable', side_effect=[False, True]):
        assert mcp_client.offline_service('github', servers, ReadError('')) == 'github'
        assert mcp_client.offline_service('github', servers, ReadError('')) is None


def test_sandbox_gateway_accepts_then_closes_unroutable_connection():
    import socket
    import threading
    from popot_agents.network import reachable

    with socket.socket() as gateway:
        gateway.bind(('127.0.0.1', 0))
        gateway.listen()
        worker = threading.Thread(target=lambda: gateway.accept()[0].close(), daemon=True)
        worker.start()
        assert not reachable(f'http://127.0.0.1:{gateway.getsockname()[1]}')
        worker.join(timeout=2)
