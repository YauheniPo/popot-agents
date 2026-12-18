"""Coverage for PR-103 branches in worker tool calls and child tasks."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents import tools as shared_tools
from popot_agents.tools import ToolInputError
from popot_agents.worker import child_tasks, tool_calls
from popot_agents.worker.tool_calls import ToolBatch, ToolCall


def test_tool_local_read_batch_and_trace_arguments_edges():
    malformed = [
        {'id': 'a', 'function': {'name': 'read_file', 'arguments': '{'}},
        {'id': 'b', 'function': {'name': 'read_file', 'arguments': '{}'}},
    ]
    assert tool_calls._local_read_batch(malformed) == {}
    non_object = [
        {'id': 'a', 'function': {'name': 'read_file', 'arguments': '[]'}},
        {'id': 'b', 'function': {'name': 'read_file', 'arguments': '{}'}},
    ]
    assert tool_calls._local_read_batch(non_object) == {}
    assert tool_calls._trace_arguments('git_clone', {'url': 'http://[bad', 'directory': 'd'}) == {
        'url_host': None, 'directory': 'd'}


def test_tool_resume_read_guard_branches():
    pause = {'retry_read': 'x', 'round': 2}
    session = SimpleNamespace(messages=[{'role': 'user', 'content': 'hi'}])
    assert tool_calls.resume_read(session, pause) is None

    session.messages = [{'role': 'assistant', 'tool_calls': []}, {'role': 'tool', 'tool_call_id': 'x'}]
    assert tool_calls.resume_read(session, pause) is None

    call = {'id': 'x', 'type': 'function', 'function': {'name': 'local', 'arguments': '{}'}}
    session = SimpleNamespace(messages=[{'role': 'assistant', 'tool_calls': [call]},
                                        {'role': 'tool', 'tool_call_id': 'x'}],
                              extra_tools={'local': {}}, mcp_tools={})
    assert tool_calls.resume_read(session, pause) is None

    call = {'id': 'x', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{}'}}
    session = SimpleNamespace(messages=[{'role': 'assistant', 'tool_calls': [call]},
                                        {'role': 'tool', 'tool_call_id': 'x'},
                                        {'role': 'system', 'content': 'tail'}],
                              extra_tools={}, mcp_tools={})
    with patch.object(tool_calls.mcp_client, 'resumable_read', return_value=False):
        assert tool_calls.resume_read(session, pause) is None

    call = {'id': 'x', 'type': 'function', 'function': {'name': 'pr_readiness', 'arguments': '{}'}}
    session = SimpleNamespace(messages=[{'role': 'assistant', 'tool_calls': [call]},
                                        {'role': 'tool', 'tool_call_id': 'x'},
                                        {'role': 'system', 'content': 'tail'}],
                              extra_tools={}, mcp_tools={})

    class FakeBatch:
        def __init__(self, *args):
            self.offline = ('github', 'offline')

        def invoke(self, *args):
            return None

    with patch.object(tool_calls, 'ToolBatch', FakeBatch), \
         patch.object(tool_calls.turn_result, 'wait_for_network', return_value='waiting') as wait:
        assert tool_calls.resume_read(session, {'retry_read': 'x', 'round': 3}) == 'waiting'
    wait.assert_called_once_with(session, 3, 'github', 'offline')


def test_tool_batch_execute_skips_non_dict_dispatch():
    reply = SimpleNamespace(finish_reason='stop')
    batch = ToolBatch(SimpleNamespace(remaining_or_none=lambda: 10, child_recovery_errors={}), 1, None, None, {})
    batch.invoke = Mock(return_value='ok')
    batch.finish = Mock(return_value='done')
    generator = batch.execute(reply, [])
    assert next(generator) is reply
    assert generator.send((None, False)) == 'ok'
    with pytest.raises(StopIteration) as stopped:
        generator.send(None)
    assert stopped.value.value == 'done'


def test_tool_invoke_rejected_and_invalid_call_identifier():
    session = SimpleNamespace(mcp_tools={}, review_progress=None, delegated_work_finished=False,
                              extra_tools={}, allowed=['x'], child_recovery_errors={})
    batch = ToolBatch(session, 1, None, None, {})
    invalid = {'id': '', 'function': {'name': 'x', 'arguments': '{}'}}
    with pytest.raises(RuntimeError, match='tool name and call ID'):
        batch.invoke(invalid, False)

    batch = ToolBatch(session, 1, None, None, {})
    with patch.object(batch, 'failure', side_effect=RuntimeError('handled')) as failure:
        with pytest.raises(RuntimeError, match='handled'):
            batch.invoke({'id': 'c1', 'function': {'name': 'x', 'arguments': '{}'}}, True)
    assert isinstance(failure.call_args.args[1], ToolInputError)


def test_tool_review_mcp_requires_scope():
    name = 'mcp__github__pull_request_review_write'
    session = SimpleNamespace(reviewer=True, mcp_tools={name: {
        'server': 'github', 'native_name': 'pull_request_review_write'}}, child_recovery_errors={})
    batch = ToolBatch(session, 1, None, None, {})
    call = ToolCall(name=name, call_id='c1', arguments={
        'method': 'approve', 'owner': '', 'repo': 'repo', 'pullNumber': 1})
    with pytest.raises(ToolInputError, match='Review operations require'):
        batch.call_mcp(call)


def test_tool_call_local_network_recovery_and_checkout_write():
    call = ToolCall(name='pr_readiness', call_id='c1', arguments={'repository': 'o/r'})
    session = SimpleNamespace(run_context={'network_recovery': True}, allowed=['pr_readiness'],
                              tool_seconds=lambda: 10, child_recovery_errors={})
    batch = ToolBatch(session, 1, None, None, {})
    with patch.object(tool_calls.tools, 'execute_tool', return_value='ok') as execute:
        assert batch.call_local(call) == 'ok'
    assert execute.call_args.kwargs.get('network_recovery') is True

    directory = str(shared_tools.WORKSPACE_ROOT / 'checkout')
    call = ToolCall(name='write_file', call_id='c2', arguments={
        'path': directory + '/file.txt', 'content': 'data'})
    session = SimpleNamespace(checkout={'directory': directory}, allowed=['write_file'],
                              tool_seconds=lambda: 10, repository_context='old', input_errors={},
                              child_recovery_errors={})
    batch = ToolBatch(session, 1, None, None, {})
    with patch.object(tool_calls.tools, 'execute_tool', return_value='written'):
        assert batch.call_local(call) == 'written'
    assert session.repository_context == ''


def test_child_assignment_and_await_tasks_validation():
    call = ToolCall(arguments={'role': 'backend_engineer', 'task': 'work'})
    session = SimpleNamespace(requirements={'repository': 'o/r', 'pullRequest': 1,
                                            'coverage_scope': 'patch', 'minimum_coverage': 100,
                                            'issues': True})
    with pytest.raises(ToolInputError, match='Select stage=pr_readiness'):
        child_tasks._assignment(session, call)

    no_requirements = SimpleNamespace(requirements=None, extra_tools={})
    bad_stage = ToolCall(arguments={'stage': 'bad'})
    with pytest.raises(ToolInputError, match='Unknown delegation stage'):
        child_tasks._assignment(no_requirements, bad_stage)
    missing_scope = ToolCall(arguments={'stage': 'pr_readiness', 'role': 'x'})
    with pytest.raises(ToolInputError, match='requires a scoped merge request'):
        child_tasks._assignment(no_requirements, missing_scope)
    session = SimpleNamespace(requirements={'repository': 'o/r', 'pullRequest': 1,
                                            'coverage_scope': 'patch', 'minimum_coverage': 100,
                                            'issues': True},
                              extra_tools={}, current_revision=lambda: '')
    with patch.object(child_tasks, 'available_roles', return_value=['code_reviewer']):
        bad_revision = ToolCall(arguments={
            'stage': 'pr_readiness', 'role': 'code_reviewer', 'revision': 'bad'})
        with pytest.raises(ToolInputError, match='full commit SHA'):
            child_tasks._assignment(session, bad_revision)

    waiting_session = SimpleNamespace(requested_wait={'x': 1})
    await_call = SimpleNamespace(name='await_tasks', arguments={})
    with pytest.raises(ToolInputError, match='one await_tasks'):
        child_tasks._await_tasks(waiting_session, await_call)
    output = json.dumps({'await_tasks': {'session_ids': ['unknown'], 'wait_for': 'all'}})
    session = SimpleNamespace(requested_wait=None, extra_tools={'await_tasks': {'call': Mock(return_value=output)}},
                              tool_seconds=lambda: 10,
                              child_results=SimpleNamespace(completed={}, failed={}))
    with pytest.raises(ToolInputError, match='known direct child'):
        child_tasks._await_tasks(session, await_call)

    completed = {'sid': {'role': 'backend_engineer'}}
    output = json.dumps({'await_tasks': {'session_ids': ['sid'], 'wait_for': 'all'}})
    session = SimpleNamespace(requested_wait=None, extra_tools={'await_tasks': {'call': Mock(return_value=output)}},
                              tool_seconds=lambda: 10,
                              child_results=SimpleNamespace(completed=completed, failed={}))
    result = json.loads(child_tasks._await_tasks(session, SimpleNamespace(name='await_tasks', arguments={})))
    assert result == {'results': [completed['sid']], 'pending': []}
    assert session.requested_wait is None


def test_child_select_check_replacement_and_handoff_edges():
    base = SimpleNamespace(owns_verification=True, run_context={}, extra_tools={})
    bad_scope_call = SimpleNamespace(arguments={
        'role': 'backend_engineer', 'task': 'work', 'scope': 'bad'})
    with pytest.raises(ToolInputError, match='scope must be'):
        child_tasks._select_child(base, bad_scope_call, None)
    other_role_call = SimpleNamespace(arguments={'role': 'other', 'task': 'work'})
    blank_task_call = SimpleNamespace(arguments={'role': 'backend_engineer', 'task': '   '})
    with patch.object(child_tasks, 'available_roles', return_value=['backend_engineer']):
        with pytest.raises(ToolInputError, match='available specialist role'):
            child_tasks._select_child(base, other_role_call, None)
        with pytest.raises(ToolInputError, match='nonempty task'):
            child_tasks._select_child(base, blank_task_call, None)

    key = ('backend_engineer', 'work')
    session = SimpleNamespace(child_results=SimpleNamespace(
        failed={key: {'pending': True, 'session_id': 'sid'}}))
    call = SimpleNamespace(delegation_key=key, completed_child=None)
    with pytest.raises(ToolInputError, match='already running'):
        child_tasks._check_replacement(session, call, None, None)
    assert call.delegation_key is None

    assessment_key = ('pr_readiness', 'o/r', 1, 'A' * 40, 'patch', 100, True)
    call = SimpleNamespace(arguments={'task': 'assess', 'role': 'backend_engineer'},
                           revision=None, delegation_key=('pr_readiness',))
    session = SimpleNamespace(role_config={}, user_updates={}, tool_evidence=[], user_context=[],
                              requirements={},
                              child_results=SimpleNamespace(failed={}, handoff_checks=lambda: []))
    with patch.object(child_tasks, 'needs_checkpoint', return_value=False), \
         patch.object(child_tasks, 'publication_policy', return_value='policy'), \
         patch.object(child_tasks, 'reusable_checks', return_value=[]), \
         patch.object(child_tasks, 'handoff_task', return_value='rendered'):
        child_tasks._handoff(session, call, assessment_key, {})
    assert call.revision == 'A' * 40
    assert call.arguments['_scope_revision'] == 'a' * 40


def test_child_delegate_clears_mismatched_completed_role():
    call = SimpleNamespace(arguments={'role': 'backend_engineer', 'task': 'fix'},
                           revision=None, completed_child=None, identity=None, delegation_key=None)
    session = SimpleNamespace(
        child_results=SimpleNamespace(failed={}, completed={'sid': {'role': 'qa_engineer'}}),
        child_recoveries={}, handoff_recoveries=set(), extra_tools={},
        tool_seconds=lambda: 10, submission_budget=1, turn_id='turn')
    with patch.object(child_tasks, '_assignment', return_value=(None, None)), \
         patch.object(child_tasks, '_select_child', return_value=('assignment', 'sid')), \
         patch.object(child_tasks, 'enforce_child_recovery', return_value=False), \
         patch.object(child_tasks, '_check_replacement'), \
         patch.object(child_tasks, '_handoff'), \
         patch.object(child_tasks, '_submit', return_value='submitted'):
        result = child_tasks._delegate(session, call)
    assert result == 'submitted'
    assert call.completed_child is None
