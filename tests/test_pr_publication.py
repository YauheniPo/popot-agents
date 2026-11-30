import json
import pytest

from popot_agents.worker import mcp_client


def test_lost_create_response_is_reconciled_before_another_write():
    from popot_agents.worker.pr_publication import create_or_find
    created = []
    operations = []
    args = dict(owner='team', repo='repo', head='feature', base='main', title='Change')

    def call(name, arguments):
        operations.append(name)
        if name == 'list_pull_requests':
            assert arguments['head'] == 'team:feature'
            assert arguments['base'] == 'main'
            return json.dumps(created)
        created.append({'number': 42, 'html_url': 'https://github.com/team/repo/pull/42',
                        'head': {'label': 'team:feature'}, 'base': {'ref': 'main'}})
        raise mcp_client.MCPTransportError('response lost')

    assert json.loads(create_or_find(args, call))['number'] == 42
    assert json.loads(create_or_find(args, call))['number'] == 42
    assert operations.count('create_pull_request') == 1


def test_uncertain_publication_keeps_transport_error():
    from popot_agents.worker.pr_publication import create_or_find
    def call(name, arguments):
        if name == 'list_pull_requests':
            return '[]'
        raise mcp_client.MCPTransportError('response lost')
    with pytest.raises(mcp_client.MCPTransportError):
        create_or_find(dict(owner='t', repo='r', head='fork:f', base='main'), call)


def test_failed_lookup_after_create_preserves_unknown_outcome():
    from popot_agents.worker.pr_publication import create_or_find
    replies = iter(['[]', mcp_client.MCPTransportError('response lost'), mcp_client.MCPToolError('lookup failed')])
    def call(name, arguments):
        item = next(replies)
        if isinstance(item, Exception):
            raise item
        return item
    with pytest.raises(mcp_client.MCPTransportError, match='response lost'):
        create_or_find(dict(owner='o', repo='r', head='f', base='main'), call)


def test_only_transient_pr_reads_are_retried(monkeypatch):
    calls = []
    async def rpc(config, name, args):
        calls.append(name)
        if len(calls) == 1:
            raise ConnectionResetError()
        return 'ok'
    monkeypatch.setattr(mcp_client, '_call_one', rpc)
    config = {'url':'https://api.githubcopilot.com/mcp/x/all'}
    assert mcp_client.call_tool(config, 'pull_request_read', {'method':'get_check_runs'}) == 'ok'
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(mcp_client.MCPTransportError):
        mcp_client.call_tool(config, 'create_pull_request', {})
    assert len(calls) == 1


@pytest.mark.parametrize('rows', ['invalid json', '{}', '[{},{}]', '[{}]'])
def test_ambiguous_lookup_never_creates(rows):
    from popot_agents.worker.pr_publication import create_or_find
    def call(name, args):
        assert name == 'list_pull_requests'
        return rows
    with pytest.raises(mcp_client.MCPToolError):
        create_or_find(dict(owner='o', repo='r', head='f', base='main'), call)


def test_create_success_and_concurrent_create_race():
    from popot_agents.worker.pr_publication import create_or_find
    args = dict(owner='o', repo='r', head='fork:f', base='main')
    with pytest.raises(mcp_client.MCPToolError):
        create_or_find({}, None)
    for result in ['{"number": 1}', mcp_client.MCPToolError('A pull request already exists for fork:f')]:
        values = iter(['[]', result, '[{"number": 1}]'])
        def call(name, params):
            value = next(values)
            if isinstance(value, Exception):
                raise value
            return value
        assert json.loads(create_or_find(args, call))['number'] == 1


def test_non_transient_create_error_is_not_replayed():
    from popot_agents.worker.pr_publication import create_or_find
    def call(name, args):
        if name == 'list_pull_requests':
            return '[]'
        raise mcp_client.MCPToolError('invalid base')
    with pytest.raises(mcp_client.MCPToolError, match='invalid base'):
        create_or_find(dict(owner='o', repo='r', head='f', base='b'), call)


@pytest.mark.parametrize('can_list', [False, True])
def test_harness_reconciles_create_using_only_discovered_tools(can_list):
    from tests.test_agent_reliability import AgentReliabilityTests
    from unittest.mock import patch
    helper = AgentReliabilityTests()
    args = dict(owner='o', repo='r', head='f', base='main', title='feature')
    create = 'mcp__github__create_pull_request'
    tools = {}
    for name in ['create_pull_request'] + (['list_pull_requests'] if can_list else []):
        key = 'mcp__github__' + name
        tools[key] = {'server':'github', 'native_name': name, 'schema': {'type':'function',
                      'function': {'name':key,'parameters':{'type':'object'}}}}
    call = {'tool_calls':[{'id':'create','function':{'name':create,'arguments':json.dumps(args)}}]}
    with patch.object(mcp_client, 'discover_tools', return_value=tools), patch.object(mcp_client, 'call_tool',
            return_value='[{"number": 42}]') as rpc:
        _, _, bodies = helper.run_sequence([call,helper.result()], role={'tools': [], 'mcpServers':{'github':{}}})
    if can_list:
        assert rpc.call_count == 1
        assert rpc.call_args.args[1] == 'list_pull_requests'
        assert any('github.com/o/r/pull/42' in str(m) for m in bodies[-1]['messages'])
    else:
        rpc.assert_not_called()
