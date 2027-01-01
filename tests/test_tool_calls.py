"""Worker tool validation, dispatch and recovery."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from popot_agents import tools as shared_tools
from popot_agents.tools import ToolInputError
from popot_agents.worker import tool_calls
from popot_agents.worker.tool_calls import ToolBatch, ToolCall


def test_malformed_read_arguments_disable_parallel_dispatch():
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



def test_invalid_clone_url_records_directory_without_a_host():
    assert tool_calls._trace_arguments('git_clone', {'url': 'http://[bad', 'directory': 'd'}) == {
        'url_host': None, 'directory': 'd'}


def test_network_recovery_only_retries_the_matching_resumable_read():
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
    session = SimpleNamespace(mcp_tools={}, review_progress=None,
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
    session = SimpleNamespace(run_context={'network_recovery': True}, allowed=['pr_readiness'], requirements=None,
                              assessment_stage=False,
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
