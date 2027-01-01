"""Coverage for PR-102 branches in the Pi session."""
import io
import json
import os
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from popot_agents.worker import turn_result
from popot_agents.worker.pi_session import run_session
from popot_agents.worker.publication_journal import PublicationBlocked
from popot_agents.worker.sonar_report import report_artifact


def _result(status='completed', answer='Result verified'):
    return {'content': json.dumps({'status': status, 'answer': answer,
        'evidence': ['verified tool evidence'], 'remaining_work': [], 'errors': []})}


def _tool(call_id, name, arguments):
    return {'id': call_id, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(arguments)}}


def _run(replies, *, role=None, state=None, run_context=None, extra_tools=None,
         env=None, task='Verify the requested work'):
    bodies = []
    state = {} if state is None else state
    replies = list(replies)

    def response(req, **kwargs):
        bodies.append(json.loads(req.data))
        message = replies.pop(0)
        choice = {'message': message}
        return io.BytesIO(json.dumps({'choices': [choice]}).encode())

    environment = {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake',
                   'HARNESS_TURN_TIMEOUT_SECONDS': '900', **(env or {})}
    with patch.dict(os.environ, environment, clear=True), \
         patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
         redirect_stderr(io.StringIO()):
        answer = run_session(task, role or {'tools': ['calculate']},
                          extra_tools=extra_tools, state=state, run_context=run_context)
    return answer, state, bodies


def _mcp_schema(native, server='github'):
    name = f'mcp__{server}__{native}'
    return name, {'server': server, 'native_name': native, 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}


def _sonar_state():
    report = {'query': {'projectKeys': ['x']}, 'size': 10, 'total': 1, 'rows': {}}
    return {'messages': [{'role': 'user', 'content': 'previous task'}],
            'outcome': {'status': 'partial', 'reason': 'inspection_loop'},
            'sonar_report': report}, report


def test_resumed_sonar_report_conflict_appends_warning():
    state, report = _sonar_state()
    artifact = report_artifact(report)
    with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[artifact]):
        _, saved, _ = _run([_result()], state=state)
    assert any('Sonar report name conflicts' in item for item in saved['outcome']['warnings'])


def test_resumed_sonar_report_export_budget_warning():
    state, _ = _sonar_state()
    real_validate = turn_result.validate_artifacts

    def validate(artifacts):
        if any(item.get('name', '').startswith('sonar-issues-') for item in artifacts):
            raise turn_result.ArtifactError('sonar report too large')
        return real_validate(artifacts)

    with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[]), \
         patch('popot_agents.worker.turn_result.validate_artifacts', side_effect=validate):
        _, saved, _ = _run([_result()], state=state)
    assert any('exceeds the available export budget' in item for item in saved['outcome']['warnings'])


def test_interactive_question_skips_other_tools_in_the_batch():
    reply = {'tool_calls': [
        _tool('ask', 'ask_user', {'question': 'Choose one?'}),
        _tool('calc', 'calculate', {'expression': '2+2'}),
    ]}
    _, state, _ = _run([reply], run_context={
        'interactive': True, 'session_id': 'a' * 16, 'role': 'project_operator'})
    assert state['outcome']['reason'] == 'user_input_required'
    assert state['outcome']['questions'][0]['question'] == 'Choose one?'
    assert any('Paused for user input' in message.get('content', '')
               for message in state['messages'] if message.get('role') == 'tool')


def test_github_publication_read_lookup_captures_complete_json():
    name, schema = _mcp_schema('create_branch')
    raw = json.dumps({'sha': 'a' * 40})
    calls = []

    def publication(native_name, args, call_native, tools):
        assert native_name == 'create_branch'
        assert 'create_branch' in tools
        return call_native('get_commit', {'owner': args['owner'], 'repo': args['repo'],
                                          'sha': 'a' * 40})

    def call_tool(server, native, params, **kwargs):
        calls.append((server, native, params, kwargs.get('on_result') is not None))
        callback = kwargs.get('on_result')
        if callback:
            callback(params, raw)
        return 'preview'

    reply = {'tool_calls': [_tool('branch', name, {
        'owner': 'o', 'repo': 'r', 'branch': 'b', 'from_branch': 'main'})]}
    with patch('popot_agents.worker.mcp_client.discover_tools',
               return_value={name: schema}), \
         patch('popot_agents.worker.mcp_client.call_tool', side_effect=call_tool), \
         patch('popot_agents.worker.tool_calls.github_publication', side_effect=publication):
        _, _, bodies = _run([reply, _result()], role={'tools': ['calculate'],
            'mcpServers': {'github': {}}}, run_context={'publication_journal': True})
    assert calls
    assert calls[0][1] == 'get_commit'
    assert calls[0][3] is True
    assert any(message.get('role') == 'tool'
               for body in bodies for message in body.get('messages', [])
               if message.get('content') == raw)


def test_publication_blocked_stops_remaining_tools_in_the_batch():
    name, schema = _mcp_schema('create_branch')
    reply = {'tool_calls': [
        _tool('branch', name, {'owner': 'o', 'repo': 'r', 'branch': 'b', 'from_branch': 'main'}),
        _tool('calc', 'calculate', {'expression': '2+2'}),
    ]}
    with patch('popot_agents.worker.mcp_client.discover_tools',
               return_value={name: schema}), \
         patch('popot_agents.worker.tool_calls.github_publication',
               side_effect=PublicationBlocked('Approve this exact publication in the AX terminal.',
                                              'publication_approval_required')):
        _, state, _ = _run([reply], role={'tools': ['calculate'], 'mcpServers': {'github': {}}},
                           run_context={'publication_journal': True})
    assert state['outcome']['reason'] == 'publication_approval_required'
    assert any('Approve this exact publication' in item for item in state['outcome']['errors'])


def test_cognee_memory_status_tool_does_not_mark_recall_read():
    client = Mock()
    client.recall.return_value = []
    name, schema = _mcp_schema('memory_status', 'cognee')
    task = 'Review https://github.com/Owner/Repo/pull/68'
    role = {'mcpServers': {'cognee': {'command': ['python', 'memory.py'],
                                      'tools': ['memory_status']}}}
    env = {'COGNEE_PASSWORD': 'private-password',
           'HARNESS_TOOL_ENV_NAMES_JSON': '["COGNEE_PASSWORD"]'}
    reply = {'tool_calls': [_tool('mem', name, {})]}
    with patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
         patch('popot_agents.worker.mcp_client.discover_tools',
               return_value={name: schema}), \
         patch('popot_agents.worker.mcp_client.call_tool',
               return_value='{}') as call_tool:
        _, state, _ = _run([reply, _result(), {'content': '{"memories":[]}'}],
                           role=role, env=env, task=task, run_context={'authorization': [task]})
    call_tool.assert_called()
    assert state['outcome']['status'] == 'completed'


def test_pi_returns_waiting_checkpoint_after_inspections_with_pending_child():
    state = {'messages': [{'role': 'user', 'content': 'previous task'}],
             'outcome': {'status': 'partial', 'reason': 'inspection_loop'},
             'failed_delegations': [[['code_reviewer', 'Assess PR 102'], {
                 'session_id': 'b' * 16, 'role': 'code_reviewer', 'pending': True,
                 'state': 'TASK_STATE_WORKING',
                 'outcome': {'status': 'partial', 'evidence': [], 'remaining_work': [],
                             'errors': []}}]]}
    replies = [{'tool_calls': [_tool(str(i), 'bash', {
               'command': f'cat version.txt | head -n {i + 1}'})]}
               for i in range(15)] + [_result()]
    with patch('popot_agents.tools.execute_tool', return_value='exit_code=0\ntext'):
        _, saved, bodies = _run(replies, role={'tools': ['bash']}, state=state)
    assert len(bodies) == 16
    assert saved['outcome']['reason'] == 'child_pending'
    assert saved['await_tasks']['session_ids'] == ['b' * 16]


def test_pr_readiness_delegation_without_session_reuses_pending_child():
    from ax_local.worker.delegation import make_tools
    tools = make_tools({'AX_DELEGATION_URL': 'http://fake', 'AX_DELEGATION_TOKEN': 'test',
                        'AX_DELEGATION_ROLES': json.dumps(['code_reviewer'])})
    sid = 'b' * 16
    delegate = Mock(return_value=json.dumps({
        'sessionId': sid, 'role': 'code_reviewer', 'pending': True, 'state': 'TASK_STATE_WORKING'}))
    tools['delegate_task']['call'] = delegate
    requirements = {'repository': 'yauhenipo/popot-agents', 'pullRequest': 102,
                    'coverage_scope': 'patch', 'minimum_coverage': 100,
                    'issues': True, 'repair': True}
    context = {'pr_requirements': requirements,
               'authorization': ['Prepare https://github.com/YauheniPo/popot-agents/pull/102']}
    assess = {'tool_calls': [_tool('assess', 'delegate_task', {
        'role': 'code_reviewer', 'stage': 'pr_readiness', 'task': 'Assess PR 102'})]}
    wait = {'tool_calls': [_tool('wait', 'await_tasks', {'session_ids': [sid]})]}
    _, state, _ = _run([assess, wait], extra_tools=tools, run_context=context)
    delegate.assert_called_once()
    assert state['await_tasks']['session_ids'] == [sid]


def test_repository_review_can_be_retried_as_a_subtask_after_a_status_only_request():
    from ax_local.worker.delegation import make_tools
    role = {'tools': ['bash'], 'permissions': {'shell': True, 'workspace': 'persistent'}}
    tools = make_tools({'AX_DELEGATION_URL': 'http://fake', 'AX_DELEGATION_TOKEN': 'test',
                        'HARNESS_ROLE_JSON': json.dumps(role),
                        'AX_DELEGATION_ROLES': json.dumps(['code_reviewer'])})
    sid = 'b' * 16
    delegate = Mock(return_value=json.dumps({
        'sessionId': sid, 'role': 'code_reviewer', 'pending': True, 'state': 'TASK_STATE_WORKING'}))
    tools['delegate_task']['call'] = delegate
    requirements = {'repository': 'team/repo', 'pullRequest': 42,
                    'coverage_scope': 'patch', 'minimum_coverage': 100,
                    'issues': True, 'repair': True}
    context = {'pr_requirements': requirements,
               'authorization': ['Review https://github.com/team/repo/pull/42']}
    work = {'role': 'code_reviewer', 'task': 'Review the patch', 'repository_path': '/workspace/repo'}
    assess = {'tool_calls': [_tool('assess', 'delegate_task', {**work, 'stage': 'pr_readiness'})]}
    review = {'tool_calls': [_tool('review', 'delegate_task', {**work, 'stage': 'subtask'})]}
    wait = {'tool_calls': [_tool('wait', 'await_tasks', {'session_ids': [sid]})]}
    _, state, bodies = _run([assess, review, wait], role=role, extra_tools=tools, run_context=context)
    assert any('stage=subtask' in m['content'] for m in bodies[1]['messages'] if m['role'] == 'tool')
    delegate.assert_called_once()
    submitted = delegate.call_args.args[0]
    assert not submitted.get('_pr_assessment')
    assert submitted['repository_path'] == work['repository_path']
    assert state['await_tasks']['session_ids'] == [sid]
