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


@pytest.mark.parametrize('conclusion,expected', [(None, 'partial'), ('failure', 'partial'), ('success', 'completed')])
def test_new_pr_requires_readback_and_ci_even_without_a_link_in_task(conclusion, expected):
    from tests.test_agent_reliability import AgentReliabilityTests
    from unittest.mock import patch
    from tests.test_async_delegation import call

    helper = AgentReliabilityTests()
    tools = {}
    for native in ('create_pull_request', 'list_pull_requests', 'pull_request_read'):
        key = 'mcp__github__' + native
        tools[key] = {'server': 'github', 'native_name': native, 'schema': {'type': 'function',
                      'function': {'name': key, 'parameters': {'type': 'object'}}}}

    def remote(server, name, args, **kwargs):
        if name == 'list_pull_requests':
            return '[]'
        if name == 'create_pull_request':
            return '{"number":42,"html_url":"https://github.com/o/r/pull/42"}'
        assert name == 'pull_request_read'
        assert args['pullNumber'] == 42
        if args['method'] == 'get':
            return json.dumps({'head': {'sha': 'd' * 40}})
        return json.dumps({'check_runs': [{'name': 'CI', 'conclusion': conclusion, 'head_sha': 'd' * 40}]})

    create = call('mcp__github__create_pull_request', dict(owner='o', repo='r', head='f', base='main', title='feature'))
    with patch.object(mcp_client, 'discover_tools', return_value=tools), patch.object(mcp_client, 'call_tool', side_effect=remote):
        _, state, _ = helper.run_sequence([create, helper.result()], role={'tools': [], 'mcpServers': {'github': {}}},
                                          run_context={'run_id': 'run', 'authorization': ['Open a PR and check CI']})
    assert state['outcome']['status'] == expected
    assert state['outcome']['revision'] == 'd' * 40
    if conclusion == 'failure':
        assert state['outcome']['verification_status'] == 'failed'


def test_branch_push_receipt_activates_ci_without_a_pull_request_or_journal():
    from tests.test_agent_reliability import AgentReliabilityTests
    from popot_agents.work_evidence import observe_tool_result

    helper = AgentReliabilityTests()
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                               'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> topic', 'push')
    state = {'run_id': 'run', 'messages': [{'role': 'user', 'content': 'Publish the branch'}],
             'tool_evidence': [push], 'outcome': {'status': 'partial'}}
    _, _, bodies = helper.run_sequence([helper.result('partial', remaining=['Check CI'])],
        state=state, run_context={'run_id': 'run', 'authorization': ['Publish the branch']})
    system = '\n'.join(m['content'] for m in bodies[0]['messages'] if m['role'] == 'system')
    assert system.count('Pending CI is unfinished work') == 1
    assert 'pushed SHA' in system
    assert 'Post-push PR observation:' not in system


def test_agent_sees_current_ci_after_work_between_checks():
    from tests.test_agent_reliability import AgentReliabilityTests
    from tests.test_async_delegation import call
    from popot_agents.work_evidence import observe_tool_result
    from unittest.mock import patch

    helper = AgentReliabilityTests()
    task = 'Fix https://github.com/o/r/pull/42'
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                               'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> topic', 'push')
    state = {'run_id': 'run', 'messages': [{'role': 'user', 'content': task}],
             'tool_evidence': [push], 'outcome': {'status': 'partial'}}
    name = 'mcp__github__pull_request_read'
    schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {'type': 'function',
              'function': {'name': name, 'parameters': {'type': 'object'}}}}
    replies = [json.dumps({'head': {'sha': 'b' * 40}})] + [
        json.dumps({'check_runs': [{'name': 'CI', 'conclusion': status, 'head_sha': 'b' * 40}]})
        for status in (None, 'success')]
    checks = {'owner': 'o', 'repo': 'r', 'pullNumber': 42, 'method': 'get_check_runs'}
    actions = [call('calculate', {'expression': '2+2'}, 'own'), call(name, checks, 'fresh'), helper.result()]
    with patch.object(mcp_client, 'discover_tools', return_value={name: schema}), \
            patch.object(mcp_client, 'call_tool', side_effect=replies):
        _, state, bodies = helper.run_sequence(actions, role={'tools': ['calculate'], 'mcpServers': {'github': {}}},
            state=state, run_context={'run_id': 'run', 'authorization': [task]})
    assert state['outcome']['status'] == 'completed'
    for body, status in zip(bodies, ['observed', 'observed', 'passed'], strict=True):
        current, = [m['content'] for m in body['messages'] if m['role'] == 'system'
                    and 'Post-push PR observation:' in m['content']]
        assert '"check_runs": "' + status + '"' in current
        system = '\n'.join(m['content'] for m in body['messages'] if m['role'] == 'system')
        assert system.count('Pending CI is unfinished work') == 1
        assert 'wait_for_ci=true' not in system
        assert 'background=true' not in system
