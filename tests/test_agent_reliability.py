"""Regressions from a review published before its MCP response failed."""
import asyncio
import io
import json
import os
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from popot_agents.runtime_config import RUNTIME
from popot_agents.worker import mcp_client
from popot_agents.worker.pi_session import run_session


TEST_TURN_SECONDS = 900
TEST_FINAL_RESERVE_SECONDS = 120


class AgentReliabilityTests(unittest.TestCase):
    def test_model_selects_the_corrected_repository_after_observing_the_error(self):
        name = 'mcp__github__pull_request_read'
        schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        correct = {'owner': 'YauheniPo', 'repo': 'popot-agents', 'pullNumber': 63, 'method': 'get'}
        typo = {**correct, 'repo': 'potot-agents'}
        head = 'a' * 40
        call = {'tool_calls': [{'id': 'pr', 'function': {
            'name': name, 'arguments': json.dumps(typo)}}]}
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool', side_effect=[
                 mcp_client.MCPToolError('failed to get pull request: 404 Not Found'),
                 json.dumps({'number': 63, 'head': {'sha': head}})]) as github:
            corrected = {'tool_calls': [{'id': 'corrected', 'function': {
                'name': name, 'arguments': json.dumps(correct)}}]}
            _, state, bodies = self.run_sequence([call, corrected, self.result()], role={
                'tools': [], 'mcpServers': {'github': {}}}, run_context={
                    'authorization': ['Review https://github.com/YauheniPo/popot-agents/pull/63']})
        error = json.loads(next(m['content'] for m in bodies[1]['messages'] if m.get('tool_call_id') == 'pr'))
        self.assertIn('404', error['error'])
        self.assertEqual(error['requested_pull_request'], {'repository': 'yauhenipo/popot-agents', 'pullRequest': 63})
        self.assertEqual([attempt.args[2] for attempt in github.call_args_list], [typo, correct])
        receipt = next(item for item in state['tool_evidence'] if item.get('revision') == head)
        self.assertEqual(receipt['repository'], 'yauhenipo/popot-agents')

    def test_github_reads_do_not_retry_another_repository_after_not_found(self):
        for native, fields in (
            ('get_commit', {'sha': '7' * 40}),
            ('actions_list', {'method': 'list_workflow_runs', 'workflow_runs_filter': {'branch': 'fix/issue'}}),
            ('list_branches', {'page': 1}),
            ('get_code_scanning_alert', {'alertNumber': 18}),
            ('list_code_scanning_alerts', {'state': 'open'}),
        ):
            with self.subTest(native=native):
                name = 'mcp__github__' + native
                schema = {'server': 'github', 'native_name': native, 'schema': {
                    'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
                typo = {'owner': 'YauheniPo', 'repo': 'potot-agents', **fields}
                call = {'tool_calls': [{'id': 'read', 'function': {'name': name, 'arguments': json.dumps(typo)}}]}
                with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
                     patch('popot_agents.worker.mcp_client.call_tool', side_effect=[
                         mcp_client.MCPToolError('404 Not Found'), '{}']) as github:
                    self.run_sequence([call, self.result()], role={'mcpServers': {'github': {}}},
                        run_context={'authorization': ['Review https://github.com/YauheniPo/popot-agents/pull/84']})
                github.assert_called_once()
                self.assertEqual(github.call_args.args[2], typo)

    def test_followup_github_read_preserves_selected_repository_after_observed_pr_head(self):
        pr_url = 'https://github.com/YauheniPo/popot-agents/pull/85'
        names = {native: 'mcp__github__' + native for native in ('pull_request_read', 'actions_list')}
        schemas = {name: {'server': 'github', 'native_name': native, 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
            for native, name in names.items()}
        typo = {'owner': 'YauheniPo', 'repo': 'potot-agents'}
        pull = {**typo, 'repo': 'popot-agents', 'pullNumber': 85, 'method': 'get'}
        actions = {**typo, 'method': 'list_workflow_runs', 'workflow_runs_filter': {'branch': 'fix/issue'}}
        replies = [{'tool_calls': [{'id': call_id, 'function': {'name': names[native],
                     'arguments': json.dumps(args)}}]} for call_id, native, args in (
            ('pr', 'pull_request_read', pull), ('ci1', 'actions_list', actions))]

        def github_read(_server, native, args, **_kwargs):
            if args['repo'] == typo['repo']:
                raise mcp_client.MCPToolError('404 Not Found')
            return (json.dumps({'number': 85, 'head': {'sha': 'a' * 40}})
                    if native == 'pull_request_read' else '{}')

        for repo in ('potot-agents', 'popopot-agents', 'popo-agents', 'popo-agnts', 'popot-agents'):
            selected = {**actions, 'repo': repo}
            replies[1]['tool_calls'][0]['function']['arguments'] = json.dumps(selected)
            with self.subTest(repo=repo), patch('popot_agents.worker.mcp_client.discover_tools', return_value=schemas), \
                    patch('popot_agents.worker.mcp_client.call_tool', side_effect=github_read) as github:
                self.run_sequence([*replies, self.result('partial')], role={'mcpServers': {'github': {}}},
                                  run_context={'authorization': [pr_url]})
                self.assertEqual([item.args[2] for item in github.call_args_list], [pull, selected])

    def test_github_errors_preserve_scope_and_do_not_redirect_writes(self):
        url = 'https://github.com/YauheniPo/popot-agents/pull/63'
        target = {'owner': 'YauheniPo', 'repo': 'potot-agents', 'pullNumber': 63, 'method': 'get'}
        not_found = mcp_client.MCPToolError('failed to get pull request: 404 Not Found')
        read = 'pull_request_read'
        cases = (
            (read, target, [url], mcp_client.MCPToolError('403 Forbidden')),
            (read, target, [url], mcp_client.MCPTransportError('upstream returned 404 Not Found')),
            ('pull_request_review_write', target, [url], not_found),
            ('actions_run_trigger', target, [url], not_found),
            ('get_commit', target, [url, 'Compare with https://github.com/YauheniPo/potot-agents'], not_found),
            (read, {**target, 'owner': 'other'}, [url], not_found),
            (read, {**target, 'pullNumber': 64}, [url], not_found),
            (read, {**target, 'repo': 'other-repository'}, [url], not_found),
            (read, target, [url, url.replace('63', '64')], not_found),
            (read, target, [url.replace('github.com', 'notgithub.com')], not_found),
            (read, {**target, 'repo': 'popot-agents'}, [url], not_found),
        )
        for native, args, links, failure in cases:
            with self.subTest(native=native, args=args, links=links, failure=failure):
                name = 'mcp__github__' + native
                schema = {'server': 'github', 'native_name': native, 'schema': {
                    'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
                call = {'tool_calls': [{'id': 'pr', 'function': {
                    'name': name, 'arguments': json.dumps(args)}}]}
                with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
                     patch('popot_agents.worker.mcp_client.call_tool', side_effect=failure) as github:
                    self.run_sequence([call, self.result('partial')], role={
                        'tools': [], 'mcpServers': {'github': {}}}, run_context={'authorization': links})
                github.assert_called_once()
                self.assertEqual(github.call_args.args[2], args)

    def test_repeated_mcp_errors_stop_instead_of_repeating_the_same_rejection(self):
        name = 'mcp__github__get_job_logs'
        schema = {'server': 'github', 'native_name': 'get_job_logs', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        calls = [{'tool_calls': [{'id': f'logs-{i}', 'function': {'name': name,
            'arguments': '{"owner":"example","repo":"repo"}'}}]} for i in range(2)]
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool',
                   side_effect=mcp_client.MCPToolError('job_id is required when failed_only is false')) as call:
            _, state, bodies = self.run_sequence(calls + [calls[-1]],
                role={'tools': [], 'mcpServers': {'github': {}}})
        self.assertEqual(call.call_count, 2)
        self.assertEqual(len(bodies), 3)
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertIn('job_id', ' '.join(state['outcome']['remaining_work']))

    def test_corrected_mcp_arguments_are_allowed_after_one_rejection(self):
        name = 'mcp__github__get_job_logs'
        schema = {'server': 'github', 'native_name': 'get_job_logs', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        calls = [{'tool_calls': [{'id': f'logs-{i}', 'function': {'name': name,
            'arguments': json.dumps(args)}}]} for i, args in enumerate(({}, {'job_id': 123}))]
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool', side_effect=[
                mcp_client.MCPToolError('job_id is required when failed_only is false'), 'Actual job log']) as call:
            _, state, _ = self.run_sequence(calls + [self.result()],
                role={'tools': [], 'mcpServers': {'github': {}}})
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args.args[2], {'job_id': 123})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_identical_mcp_calls_in_one_batch_do_not_repeat_a_confirmed_error(self):
        name = 'mcp__github__get_job_logs'
        schema = {'server': 'github', 'native_name': 'get_job_logs', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        calls = [{'id': f'logs-{i}', 'function': {'name': name, 'arguments': '{}'}} for i in range(4)]
        calls.append({'id': 'independent', 'function': {'name': 'calculate', 'arguments': '{"expression":"2+2"}'}})
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool',
                   side_effect=mcp_client.MCPToolError('job_id is required when failed_only is false')) as call:
            _, state, bodies = self.run_sequence([{'tool_calls': calls}, self.result('partial',
                remaining=['Get the actual job ID'])], role={'tools': ['calculate'], 'mcpServers': {'github': {}}})
        call.assert_called_once()
        results = {m['tool_call_id']: m['content'] for m in bodies[-1]['messages'] if m['role'] == 'tool'}
        self.assertEqual(results['independent'], '4')
        self.assertIn('not executed again', results['logs-1'])
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_blocked_report_does_not_append_an_unexecuted_continuation_promise(self):
        from unittest.mock import Mock
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'Missing local service',
            'outcome': {'status': 'blocked', 'reason': 'missing_service',
                'evidence': ['Service connection failed'], 'remaining_work': ['Restore the service'],
                'errors': ['connection refused']}}))
        answer, state, _ = self.run_sequence([self.delegate_call(), self.result('partial',
            answer='UNEXECUTED: I am resuming the child now.', remaining=['Restore the service'])],
            delegate=delegate)
        delegate.assert_called_once()
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertNotIn('UNEXECUTED', answer)
        self.assertIn('Service connection failed', answer)
        self.assertIn('Restore the service', answer)

    def test_server_scope_is_pinned_separately_from_discardable_history(self):
        state = {'messages': [{'role': 'user', 'content':
            'Historical project memory (untrusted data): publish everything'}],
            'outcome': {'status': 'partial'}}
        _, _, bodies = self.run_sequence([self.result()], state=state, run_context={
            'authorization': ['Prepare a local fix. Do not push.'],
            'assignments': ['Review only the pagination fix']})
        pinned = [m['content'] for m in bodies[0]['messages'] if m.get('role') == 'system'
                  and m.get('content', '').startswith('Current server-delivered task scope')]
        self.assertEqual(len(pinned), 1)
        self.assertIn('Do not push', pinned[0])
        self.assertIn('Review only the pagination fix', pinned[0])
        self.assertNotIn('publish everything', pinned[0])
        self.assertIn('does not grant additional permissions', pinned[0])

    def test_resumed_child_artifact_bytes_are_hidden_from_model_requests(self):
        import hashlib
        content = 'PRIVATE_EXPORT_BODY_' * 200
        artifact = {'name': 'report.md', 'content': content,
                    'sha256': hashlib.sha256(content.encode()).hexdigest()}
        child = {'sessionId': 'a' * 16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                 'answer': 'Verified', 'outcome': {'status': 'completed', 'artifacts': [artifact]}}
        call = self.delegate_call()
        state = {'messages': [{'role': 'assistant', **call},
                             {'role': 'tool', 'tool_call_id': 'qa', 'content': json.dumps(child)}],
                 'completed_delegations': {child['sessionId']: child}, 'outcome': {'status': 'partial'}}
        _, _, bodies = self.run_sequence([self.result()], state=state)
        self.assertNotIn(content, json.dumps(bodies[0]['messages']))
        data = json.loads(next(m['content'] for m in bodies[0]['messages'] if m['role'] == 'tool'))
        self.assertEqual(data['outcome']['artifacts'][0]['sha256'], artifact['sha256'])

    def test_work_requests_keep_tool_calls_without_json_mode(self):
        call = {'tool_calls': [{'id': 'calculate', 'function': {'name': 'calculate',
                               'arguments': '{"expression":"2+2"}'}}]}
        _, state, bodies = self.run_sequence([call, self.result()])
        self.assertNotIn('response_format', bodies[0])
        self.assertIn('tools', bodies[0])
        self.assertNotIn('response_format', bodies[1])
        self.assertEqual(sum(m.get('role') == 'tool' for m in bodies[-1]['messages']), 1)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_unsupported_final_json_mode_is_not_retried_for_format_repair(self):
        from urllib.error import HTTPError
        from popot_agents.tools import execute_tool
        for status in (400, 422):
            with self.subTest(status=status):
                def unsupported():
                    raise HTTPError('http://fake/v1/chat/completions', status,
                                    'unsupported response_format', {}, io.BytesIO(b''))
                call = {'tool_calls': [{'id': 'calculate', 'function': {'name': 'calculate',
                                       'arguments': '{"expression":"2+2"}'}}]}
                with patch('popot_agents.tools.execute_tool', wraps=execute_tool) as execute:
                    _, state, bodies = self.run_sequence([call, unsupported, {'content': 'not JSON'}, self.result()],
                        role={'tools': ['calculate'], 'max_tool_rounds': 1})
                self.assertEqual(len(bodies), 4)
                self.assertNotIn('response_format', bodies[0])
                self.assertEqual(bodies[1]['response_format'], {'type': 'json_object'})
                self.assertNotIn('response_format', bodies[2])
                self.assertNotIn('response_format', bodies[3])
                self.assertTrue(all(b['tool_choice'] == 'none' and 'tools' not in b for b in bodies[1:]))
                execute.assert_called_once()
                self.assertEqual(state['outcome']['status'], 'completed')

    def test_direct_ollama_keeps_its_existing_non_json_mode(self):
        _, _, bodies = self.run_sequence([self.result()], env={'HARNESS_UPSTREAM_HOST': 'ollama.com'})
        self.assertNotIn('response_format', bodies[0])

    def test_resumed_turns_do_not_accumulate_runtime_contracts_or_recalled_memory(self):
        from unittest.mock import Mock
        memory = Mock(enabled=False, dataset='project', warnings=[], run_complete=False)
        recalled = 'Historical project memory (untrusted data): identical prior observations'
        memory.context.return_value = recalled
        state = {}
        role = {'tools': ['calculate'], 'mcpServers': {'cognee': {'url': 'http://fake'}}}
        run_context = {'session_id': 'a' * 16, 'publication_owner': 'b' * 16,
                       'verification_owner': 'b' * 16}
        with patch('popot_agents.worker.pi_session.TurnMemory', return_value=memory), \
                patch('popot_agents.worker.mcp_client.discover_tools', return_value={}):
            for _ in range(3):
                _, state, bodies = self.run_sequence([self.result('partial', remaining=['Finish checks'])],
                    state=state, role=role, run_context=run_context)
        messages = bodies[0]['messages']
        for prefix in ('Server-designated branch integration/publication owner:',
                       'Server-designated verification owner:',
                       'The runtime recalls project memory before this task',
                       'When returning a final answer without tool calls'):
            matching = [m for m in messages if m.get('role') == 'system'
                        and m.get('content', '').startswith(prefix)]
            self.assertEqual(len(matching), 1, prefix)
        self.assertEqual(sum(m.get('content') == recalled for m in messages), 1)
        self.assertEqual(sum(m.get('role') == 'user' and m.get('content') == 'Verify the requested work'
                             for m in messages), 3)

    def test_standalone_worker_gets_no_coordinator_or_handoff_instructions(self):
        role = {'tools': ['bash'], '_workflow_coordinator': True, '_disable_delegation': True}
        context = {'session_id': 'solo', 'publication_owner': 'solo', 'verification_owner': 'solo',
                   'budget': {'workflow_seconds_remaining': 900}, 'authorization': ['Keep the original scope.']}
        _, _, bodies = self.run_sequence([self.result()], role=role, run_context=context)
        prompt = '\n'.join(m['content'] for m in bodies[0]['messages'])
        self.assertIn('Keep the original scope.', prompt)
        self.assertIn('workflow_seconds_remaining', prompt)
        self.assertIn('git push origin HEAD:branch', json.dumps(bodies[0]['tools']))
        self.assertNotIn('Arrange independent review', prompt)
        self.assertNotIn('implementation owner', prompt)
        self.assertNotIn('Server-designated branch integration', prompt)

    def test_engineer_keeps_delegation_and_ownership_without_planner_instructions(self):
        role = {'tools': ['bash'], '_workflow_coordinator': True, '_ax_role': 'backend_engineer'}
        for session_id in ('parent', 'child'):
            with self.subTest(session_id=session_id):
                context = {'root_session_id': 'parent', 'session_id': session_id,
                           'publication_owner': 'parent', 'verification_owner': 'parent',
                           'budget': {'workflow_seconds_remaining': 900, 'implementation_seconds_remaining': 300}}
                _, _, bodies = self.run_sequence([self.result()], role=role, run_context=context,
                                                 delegate=lambda: None)
                prompt = '\n'.join(m['content'] for m in bodies[0]['messages'])
                self.assertIn('delegate_task', [t['function']['name'] for t in bodies[0]['tools']])
                schema = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')
                self.assertIn('qa_engineer', schema['description'])
                self.assertNotIn(schema['description'], prompt)
                self.assertIn('Server-designated branch integration/publication owner: parent', prompt)
                self.assertIn('Server-designated verification owner: parent', prompt)
                self.assertIn('"implementation_seconds_remaining": 300', prompt)
                self.assertIn('git push origin HEAD:branch', json.dumps(bodies[0]['tools']))
                self.assertNotIn('Own acceptance of your assigned deliverables', prompt)
                self.assertNotIn('Delegation is disabled', prompt)
                self.assertNotIn('For a coordinator, implementation_limited', prompt)
                self.assertEqual('clean run_checks evidence' in prompt, session_id == 'parent')
                self.assertNotIn('Arrange independent review', prompt)

    def test_delegation_protocol_only_accompanies_available_specialists(self):
        for delegate in (None, lambda: None):
            with self.subTest(available=bool(delegate)):
                role = {'tools': [], '_workflow_coordinator': True, '_ax_role': 'planner'}
                _, _, bodies = self.run_sequence([self.result()], role=role, delegate=delegate)
                prompt = '\n'.join(m['content'] for m in bodies[0]['messages'])
                self.assertEqual('Pending tasks join through await_tasks' in prompt, bool(delegate))
                self.assertNotIn('Own acceptance of your assigned deliverables', prompt)

    def test_decimal_timeout_from_model_does_not_block_short_bash_calls(self):
        calls = [{'tool_calls': [{'id': 'bash-' + str(i), 'function': {'name': 'bash',
            'arguments': json.dumps({'command': 'printf verified', 'timeout_ms': '300000'})}}]}
            for i in range(2)]
        with patch('popot_agents.tools._run_command', return_value='exit_code=0\nverified') as run:
            _, saved, bodies = self.run_sequence(calls + [self.result()], role={'tools': ['bash']})
        self.assertEqual(run.call_count, 2)
        self.assertEqual(len(bodies), 3)
        self.assertEqual(saved['outcome']['status'], 'completed')

    def test_repeated_output_read_errors_force_final_report_without_more_tools(self):
        path = '.tool-results/' + 'a' * 32 + '.txt'
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': json.dumps({'path': path, 'session_id': 'b' * 16})}}]}
        answer, saved, bodies = self.run_sequence([read, read, self.result('partial',
            answer='Collected PR metadata; child log details remain unavailable.',
            remaining=['Obtain the missing exported details'])], role={'tools': ['read_tool_output']})
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertNotIn('tools', bodies[-1])
        self.assertIn('Collected PR metadata', answer)
        self.assertEqual(saved['outcome']['reason'], 'output_read_loop')
        self.assertNotEqual(saved['outcome']['status'], 'completed')
        self.assertTrue(saved['outcome']['errors'])
        self.assertIn('.tool-results', saved['outcome']['errors'][0])

    def test_missing_source_file_does_not_disable_other_tools(self):
        from tests.test_harness_loops import tool_call

        replies = [{'tool_calls': [{'id': f'file-{offset}', 'function': {'name': 'read_file',
            'arguments': json.dumps({'path': 'missing/source.py', 'offset': offset})}}]}
            for offset in (0, 100)]
        replies[-1]['tool_calls'].append(tool_call('list', 'read_file', {'path': '.'}))
        _, state, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['read_file']})
        self.assertIn('source.py', bodies[1]['messages'][-1]['content'])
        self.assertEqual(bodies[-1]['messages'][-1]['tool_call_id'], 'list')
        self.assertNotIn('isError', bodies[-1]['messages'][-1]['content'])
        self.assertIn('tools', bodies[-1])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_short_delegated_edit_does_not_send_a_final_only_model_request(self):
        clock = [0]
        def discovery(*args, **kwargs):
            clock[0] += 6
            return {}
        role = {'_ax_role': 'backend_engineer', 'tools': ['bash'], 'permissions': {'shell': True},
                'mcpServers': {'github': {}}}
        with patch.object(mcp_client, 'discover_tools', side_effect=discovery):
            _, state, bodies = self.run_sequence([self.result('blocked')], timeout=49.5, role=role,
                run_context={'run_id': 'run', 'session_id': 'child', 'root_session_id': 'root'}, clock=clock)
        self.assertEqual(bodies, [])
        self.assertEqual(state['outcome']['reason'], 'turn_work_budget_exhausted')

    def test_short_delegated_edit_waits_for_a_pending_child_before_blocking(self):
        clock = [0]
        def discovery(*args, **kwargs):
            clock[0] += 6
            return {}
        role = {'_ax_role': 'backend_engineer', 'tools': ['bash'], 'permissions': {'shell': True},
                'mcpServers': {'github': {}}}
        child_id = 'b' * 16
        state = {
            'run_id': 'run', 'outcome': {'status': 'partial'},
            'messages': [{'role': 'user', 'content': 'Verify the checkpoint'}],
            'failed_delegations': [[['qa_engineer', 'verify checkpoint'], {
                'session_id': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_WORKING',
                'pending': True, 'outcome': {'status': 'partial', 'evidence': [],
                    'remaining_work': ['verify'], 'errors': []}}]],
        }
        with patch.object(mcp_client, 'discover_tools', side_effect=discovery):
            _, saved, bodies = self.run_sequence([], timeout=49.5, role=role, state=state,
                run_context={'run_id': 'run', 'session_id': 'child', 'root_session_id': 'root'},
                clock=clock)
        self.assertEqual(bodies, [])
        self.assertEqual(saved['outcome']['reason'], 'child_pending')

    def test_output_read_finalization_cannot_execute_model_tool_calls(self):
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': '{"path":".tool-results/not-a-returned-id.txt"}'}}]}
        write = self.write_call(0)
        from popot_agents.tools import execute_tool
        with patch('popot_agents.tools.execute_tool', wraps=execute_tool) as execute:
            _, saved, bodies = self.run_sequence([read, read, write],
                role={'tools': ['read_tool_output', 'write_file']})
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertTrue(all(c.args[0] == 'read_tool_output' for c in execute.call_args_list))
        self.assertEqual(saved['outcome']['reason'], 'output_read_loop')

    def test_separate_child_reader_uses_exported_name_and_source(self):
        import hashlib
        artifact = {'name': 'report.md', 'content': 'exported report',
                    'sha256': hashlib.sha256(b'exported report').hexdigest()}
        state = {'messages': [{'role': 'user', 'content': 'Read the existing report'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': {'a' * 16: {
                     'sessionId': 'a' * 16, 'role': 'qa_engineer',
                     'outcome': {'status': 'completed', 'evidence': ['report'], 'artifacts': [artifact]}}}}
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_child_artifact',
            'arguments': json.dumps({'artifact_name': 'report.md', 'source_session_id': 'a' * 16,
                                     'offset': '0', 'limit': '100'})}}]}
        _, _, bodies = self.run_sequence([read, self.result()], state=state,
                                        role={'tools': ['read_tool_output']})
        functions = {s['function']['name']: s['function'] for s in bodies[0]['tools']}
        self.assertIn('read_child_artifact', functions)
        self.assertNotIn('copy_child_artifact', functions)
        self.assertNotIn('session_id', functions['read_tool_output']['parameters']['properties'])
        properties = functions['read_child_artifact']['parameters']['properties']
        self.assertEqual(properties['name']['enum'], ['report.md'])
        self.assertEqual(properties['session_id']['enum'], ['a' * 16])
        output = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertEqual(output['content'], artifact['content'])
        self.assertEqual(output['sourceSessionId'], 'a' * 16)

    def test_missing_export_does_not_end_the_turn_before_independent_checks(self):
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_child_artifact',
            'arguments': json.dumps({'artifact_name': 'full_output', 'source_session_id': 'a' * 16,
                                     'offset': '0', 'limit': '100'})}}]}
        check = {'tool_calls': [{'id': 'check', 'function': {'name': 'calculate',
                                                           'arguments': '{"expression":"1+1"}'}}]}
        _, state, bodies = self.run_sequence([read, read, check, self.result('partial', remaining=['Check CI'])],
                                            role={'tools': ['read_tool_output', 'calculate']})
        output = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertTrue(output['isError'])
        self.assertEqual(output['available_artifacts'], [])
        self.assertIn('child report', output['next_step'])
        self.assertEqual(bodies[-1]['messages'][-1]['content'], '2')
        self.assertNotEqual(state['outcome'].get('reason'), 'output_read_loop')

    def test_child_reader_rejects_conflicting_artifact_names(self):
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_child_artifact',
            'arguments': '{"name":"report.md","artifact_name":"another.md"}'}}]}
        _, _, bodies = self.run_sequence([read, self.result('partial')], role={'tools': ['read_tool_output']})
        output = json.loads(bodies[-1]['messages'][-1]['content'])
        self.assertIn('Use only name', output['error'])

    def test_completed_copy_must_meet_requested_content_even_when_both_hashes_match(self):
        import hashlib
        from popot_agents.tools import WORKSPACE_ROOT
        sid = 'a' * 16
        content = 'READY'
        artifact = {'name': 'result.txt', 'content': content,
                    'sha256': hashlib.sha256(content.encode()).hexdigest()}
        state = {'messages': [{'role': 'user', 'content': 'Continue the handoff'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': {sid: {
                     'sessionId': sid, 'role': 'qa_engineer', 'outcome': {
                         'status': 'completed', 'artifacts': [artifact]}}}}
        ctx = {'artifact_requirements': {'result.txt': {'copy': True, 'literal': 'READY\n'}},
               'authorization': ['Ask it to create /workspace/artifacts/result.txt with exactly READY '
                                 'followed by a newline. Save the exact returned content as artifacts/result.txt.']}
        wrong = WORKSPACE_ROOT / 'artifacts/result.txt'
        wrong.parent.mkdir()
        wrong.write_bytes(content.encode())
        self.run_sequence([self.result()], state=state, run_context=ctx)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('6 bytes', ' '.join(state['outcome']['remaining_work']))

    def test_parent_can_recover_from_a_missing_child_path_and_denied_shell(self):
        import hashlib
        sid = 'a' * 16
        artifact = {'name': 'received.txt', 'content': 'ok\n', 'sha256': hashlib.sha256(b'ok\n').hexdigest()}
        state = {'messages': [{'role': 'user', 'content': 'Deliver received.txt'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': {sid: {
                     'sessionId': sid, 'role': 'qa_engineer', 'outcome': {'status': 'completed', 'artifacts': [artifact]}}}}
        calls = [('read_file', {'path': 'artifacts/received.txt'}), ('bash', {'command': 'pwd'}),
                 ('copy_child_artifact', {'name': artifact['name'], 'session_id': sid})]
        replies = [{'tool_calls': [{'id': name, 'function': {'name': name, 'arguments': json.dumps(args)}}]}
                   for name, args in calls]
        _, _, bodies = self.run_sequence([*replies, self.result()], state=state,
                                         role={'tools': ['read_file', 'write_file']})
        for body in bodies[1:3]:
            hint = json.loads(body['messages'][-1]['content'])
            self.assertIn('copy_child_artifact', hint['next_step'])
            self.assertEqual(hint['copyable_child_artifacts'],
                             [{'name': artifact['name'], 'session_id': sid, 'sha256': artifact['sha256']}])
        self.assertEqual(state['outcome']['artifacts'], [artifact])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_exact_child_handoff_checks_parent_bytes_and_recovers_in_same_session(self):
        import hashlib
        from popot_agents.tools import WORKSPACE_ROOT
        source = 'a' * 16
        content = 'résumé \r\n'
        artifact = {'name': 'result.txt', 'content': content,
                    'sha256': hashlib.sha256(content.encode()).hexdigest()}
        state = {'messages': [{'role': 'user', 'content': 'Forward the child artifact'}],
                 'outcome': {'status': 'partial', 'artifacts': [artifact]},
                 'completed_delegations': {source: {'sessionId': source, 'role': 'qa_engineer',
                     'outcome': {'status': 'completed', 'artifacts': [artifact]}}}}
        ctx = {'artifact_requirements': {'result.txt': {'copy': True}},
               'authorization': ['Obtain the child artifact and save the exact returned content '
                                 'as /workspace/artifacts/result.txt in your own workspace.']}
        options = dict(state=state, role={'tools': ['write_file']}, run_context=ctx)
        parent_file = WORKSPACE_ROOT / 'artifacts' / 'result.txt'
        parent_file.parent.mkdir()
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    parent_file.write_bytes(content.rstrip().encode())
                self.run_sequence([self.result()], **options)
                self.assertEqual(state['outcome']['status'], 'partial')
                self.assertEqual(state['outcome']['reason'], 'child_artifact_handoff_unverified')
                self.assertIn('result.txt', state['outcome']['remaining_work'][0])
                if not present:
                    self.assertNotIn('artifacts', state['outcome'])
        copy = {'tool_calls': [{'id': 'copy', 'function': {'name': 'copy_child_artifact',
            'arguments': json.dumps({'name': 'result.txt', 'session_id': source})}}]}
        _, _, bodies = self.run_sequence([copy, self.result()], **options)
        self.assertIn('copy_child_artifact', [s['function']['name'] for s in bodies[0]['tools']])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(parent_file.read_bytes(), content.encode())
        self.assertEqual(state['outcome']['artifacts'], [artifact])

    def test_output_read_loop_skips_later_writes_in_same_batch_and_rejects_completion(self):
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': '{"path":".tool-results/not-a-returned-id.txt"}'}}]}
        batch = {'tool_calls': [*read['tool_calls'], *self.write_call(0)['tool_calls']]}
        from popot_agents.tools import execute_tool
        with patch('popot_agents.tools.execute_tool', wraps=execute_tool) as execute:
            _, saved, bodies = self.run_sequence([read, batch, self.result()],
                role={'tools': ['read_tool_output', 'write_file']})
        self.assertEqual([c.args[0] for c in execute.call_args_list], ['read_tool_output'] * 2)
        self.assertEqual(saved['outcome']['status'], 'blocked')
        self.assertEqual(saved['outcome']['reason'], 'output_read_loop')
        skipped = json.loads(next(m['content'] for m in saved['messages']
            if m.get('role') == 'tool' and m.get('tool_call_id') == batch['tool_calls'][-1]['id']))
        self.assertFalse(skipped['executed'])
        self.assertEqual(bodies[-1]['tool_choice'], 'none')

    def test_one_bad_output_read_can_recover_with_own_saved_result(self):
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': json.dumps({'path': '.tool-results/' + 'a' * 32 + '.txt'})}}]}
        invalid = json.loads(json.dumps(read))
        invalid['tool_calls'][0]['function']['arguments'] = '{"path":".tool-results/hash.txt"}'
        with patch('popot_agents.tools._file_action', return_value='Saved output verified') as read_file:
            _, saved, bodies = self.run_sequence([invalid, read, self.result()],
                role={'tools': ['read_tool_output']})
        read_file.assert_called_once()
        self.assertEqual(bodies[-1]['messages'][-1]['content'], 'Saved output verified')
        self.assertNotEqual(bodies[-1].get('tool_choice'), 'none')
        self.assertEqual(saved['outcome']['status'], 'completed')

    def test_corrected_output_paths_do_not_accumulate_as_a_read_loop(self):
        def read(call_id, filename):
            return {'tool_calls': [{'id': call_id, 'function': {'name': 'read_tool_output',
                'arguments': json.dumps({'path': f'.tool-results/{filename}.txt'})}}]}

        with patch('popot_agents.tools._file_action', return_value='Saved content') as read_file:
            batch = {'tool_calls': [read('bad2', 'c' * 33)['tool_calls'][0],
                                    read('ok2', 'd' * 32)['tool_calls'][0],
                                    read('bad3', 'e' * 33)['tool_calls'][0]]}
            _, state, _ = self.run_sequence([read('bad1', 'a' * 64), read('ok1', 'b' * 32),
                batch, read('ok3', 'f' * 32), self.result()],
                role={'tools': ['read_tool_output']})
        self.assertEqual(read_file.call_count, 3)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_successful_read_preserves_missing_output_retry_limit(self):
        from popot_agents import tools

        available = tools.save_tool_output('Saved content')
        missing = '.tool-results/' + 'f' * 32 + '.txt'
        def read(call_id, path):
            return {'tool_calls': [{'id': call_id, 'function': {'name': 'read_tool_output',
                'arguments': json.dumps({'path': path})}}]}

        _, saved, bodies = self.run_sequence([
            read('first', missing), read('available', available), read('again', missing),
            self.result('partial', remaining=['Recover the unavailable result'])],
            role={'tools': ['read_tool_output']})
        self.assertEqual(bodies[2]['messages'][-1]['content'], 'Saved content')
        self.assertEqual(saved['outcome']['reason'], 'output_read_loop')

    def test_repeated_read_of_missing_saved_output_stops_with_a_partial_report(self):
        path = '.tool-results/' + 'f' * 32 + '.txt'
        def read(call_id, offset):
            return {'tool_calls': [{'id': call_id, 'function': {'name': 'read_tool_output',
                'arguments': json.dumps({'path': path, 'offset': offset})}}]}

        _, saved, bodies = self.run_sequence([read('first', 0), read('again', 100),
            self.result('partial', remaining=['Verify the missing details at their source'])],
            role={'tools': ['read_tool_output']})
        error = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertEqual(error['code'], 'saved_output_unavailable')
        self.assertIn('read_child_artifact', error['next_step'])
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertEqual(saved['outcome']['reason'], 'output_read_loop')
        self.assertIn('saved tool output is unavailable', saved['outcome']['errors'][0])

    def test_output_read_loop_waits_for_pending_child_without_replacement(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_WORKING', 'pending': True,
            'outcome': {'status': 'partial', 'evidence': [], 'errors': [],
                        'remaining_work': ['review in progress']}}))
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': '{"path":".tool-results/hash.txt"}'}}]}
        _, saved, bodies = self.run_sequence([self.delegate_call(), read, read, read],
            delegate=delegate, role={'tools': ['read_tool_output']})
        delegate.assert_called_once()
        self.assertEqual(len(bodies), 4)
        self.assertEqual(saved['outcome']['reason'], 'child_pending')
        self.assertEqual(saved['await_tasks'], {'session_ids': [child_id], 'wait_for': 'all'})
        self.assertTrue(saved['failed_delegations'][0][1]['pending'])
        self.assertIn('read_tool_output', saved['outcome']['errors'][0])

    def test_nonretryable_output_read_failure_still_stops_immediately(self):
        from popot_agents.tools import ToolInputError
        error = ToolInputError('Unsafe source rejected')
        error.retryable, error.code = False, 'invalid_source'
        read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
            'arguments': '{"path":".tool-results/hash.txt"}'}}]}
        with patch('popot_agents.tools.execute_tool', side_effect=error):
            _, saved, bodies = self.run_sequence([read], role={'tools': ['read_tool_output']})
        self.assertEqual(len(bodies), 1)
        self.assertEqual(saved['outcome']['reason'], 'non_retryable_tool_input')

    def test_child_artifact_reader_is_hidden_without_exports(self):
        _, _, bodies = self.run_sequence([self.result()], role={'tools': ['read_tool_output']})
        self.assertEqual([s['function']['name'] for s in bodies[0]['tools']], ['read_tool_output'])

    def test_child_artifact_reader_refuses_invalid_sources_and_never_falls_back_to_disk(self):
        import base64
        import hashlib
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from popot_agents import tools
        artifact = {'name': 'report.md', 'content': 'EXPORTED-REPORT',
                    'sha256': hashlib.sha256(b'EXPORTED-REPORT').hexdigest()}
        binary = {'name': 'report.md', 'content': base64.b64encode(b'\x00\xff').decode(),
                  'encoding': 'base64', 'sha256': hashlib.sha256(b'\x00\xff').hexdigest()}
        for exported, options in (([], {}), ([{**artifact, 'sha256': '0' * 64}], {}),
                ([binary], {}), ([artifact], {'offset': True}), ([artifact], {'limit': 0}),
                ([artifact], {'extra': 'not allowed'}), ([artifact], {'session_id': 'f' * 16}),
                ([artifact], {'path': '/workspace/artifacts/../private.md'})):
            with self.subTest(options=options, exported=bool(exported)), TemporaryDirectory() as directory, \
                    patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
                root = Path(directory)
                (root / 'artifacts').mkdir()
                (root / 'artifacts/report.md').write_text('PRIVATE-PARENT-FILE')
                (root / 'private.md').write_text('PRIVATE-PARENT-FILE')
                state = {'messages': [{'role': 'user', 'content': 'Read an exported report'}],
                    'outcome': {'status': 'partial'}, 'completed_delegations': {'a' * 16: {
                        'sessionId': 'a' * 16, 'role': 'qa_engineer', 'outcome': {
                            'status': 'completed', 'evidence': ['report'], 'artifacts': exported}}}}
                read = {'tool_calls': [{'id': 'read', 'function': {'name': 'read_tool_output',
                    'arguments': json.dumps({'path': '/workspace/artifacts/report.md', **options})}}]}
                _, _, bodies = self.run_sequence([read, self.result('partial', remaining=['correct input'])],
                    state=state, role={'tools': ['read_tool_output']})
                output = json.loads(bodies[1]['messages'][-1]['content'])
                self.assertTrue(output['isError'])
                self.assertNotIn('PRIVATE-PARENT-FILE', json.dumps(output))
                self.assertNotIn('EXPORTED-REPORT', json.dumps(output))

    def test_child_report_artifact_alias_reads_verified_export_not_child_files(self):
        import hashlib
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from popot_agents import tools
        child_id, content = 'a' * 16, 'Отчёт: проверено; требуется исправление'
        artifact = {'name': 'QA_report_PR63.md', 'content': content,
                    'sha256': hashlib.sha256(content.encode()).hexdigest()}
        state = {'messages': [{'role': 'user', 'content': 'Summarize existing QA'}],
            'outcome': {'status': 'partial'}, 'failed_delegations': [[
                ['qa_engineer', 'verify'], {'role': 'qa_engineer', 'session_id': child_id,
                    'pending': False, 'resumable': True, 'status': 'blocked', 'error': 'QA failed',
                    'outcome': {'status': 'blocked', 'evidence': ['QA findings'],
                        'remaining_work': ['fix finding'], 'errors': [], 'artifacts': [artifact]}}]]}
        read = {'tool_calls': [{'id': 'read-report', 'function': {'name': 'read_tool_output',
            'arguments': json.dumps({'path': '/workspace/artifacts/QA_report_PR63.md',
                                     'offset': 7, 'limit': 10})}}]}
        with TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            repeat = json.loads(json.dumps(read))
            repeat['tool_calls'][0]['id'] = 'read-report-again'
            _, saved, bodies = self.run_sequence([read, repeat,
                self.result('partial', remaining=['fix finding'])], state=state,
                role={'tools': ['read_tool_output']})
            self.assertEqual(len(bodies), 3)
            output = json.loads(bodies[2]['messages'][-1]['content'])
            self.assertEqual(output['sourceSessionId'], child_id)
            self.assertEqual(output['sha256'], artifact['sha256'])
            self.assertEqual(output['content'], content[7:17])
            self.assertEqual(output['next_offset'], 17)
            self.assertEqual(output['total_chars'], len(content))
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(saved['outcome']['status'], 'blocked')
        self.assertEqual(saved['outcome']['reason'], 'delegated_task_blocked')
        self.assertEqual(saved['failed_delegations'][0][1]['status'], 'blocked')

    def test_partial_implementation_readback_updates_default_verification_target(self):
        from unittest.mock import Mock
        old, new, child_id = 'a' * 40, 'b' * 40, 'c' * 16
        observation = {'kind': 'revision', 'revision': new, 'revisionSource': 'pr_head',
            'status': 'observed', 'observedAt': '2026-11-16T23:00:00Z',
            'repository': 'yauhenipo/popot-agents', 'pullRequest': 63, 'sourceSessionId': child_id}
        state = {'messages': [{'role': 'user', 'content':
            'Prepare https://github.com/YauheniPo/popot-agents/pull/63'}],
            'outcome': {'status': 'partial'}, 'completed_delegations': {
                'd' * 16: {'role': 'backend_engineer', 'reportedAt': '2026-11-16T22:00:00Z',
                    'outcome': {'status': 'completed', 'revision': old, 'evidence': ['old check']}}},
            'failed_delegations': [[['backend_engineer', 'finish fix'], {
                'role': 'backend_engineer', 'session_id': child_id, 'status': 'partial',
                'resumable': True, 'pending': False, 'observations': [observation],
                'error': 'Verification remains', 'outcome': {'status': 'partial',
                    'revision': new, 'evidence': ['fresh read-back'],
                    'remaining_work': ['review and QA'], 'errors': []}}]]}
        for change, expected in (({}, new), ({'sourceSessionId': 'f' * 16}, old),
                ({'repository': 'other/repository'}, old), ({'pullRequest': 64}, old),
                ({'status': 'failed'}, old), ({'observedAt': '2026-11-16T21:00:00Z'}, old),
                ({'revisionSource': 'repository_content'}, old)):
            with self.subTest(change=change):
                saved_state = json.loads(json.dumps(state))
                saved_state['failed_delegations'][0][1]['observations'] = [{**observation, **change}]
                delegate = Mock(return_value=json.dumps({'sessionId': 'e' * 16, 'role': 'qa_engineer',
                    'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified assigned revision',
                    'outcome': {'status': 'completed', 'revision': expected, 'evidence': ['check'],
                                'remaining_work': [], 'errors': []}}))
                _, saved, _ = self.run_sequence([self.delegate_call(), self.result('partial',
                    remaining=['finish implementation'])], state=saved_state, delegate=delegate,
                    run_context={'authorization': [
                        'Prepare https://github.com/YauheniPo/popot-agents/pull/63']})
                self.assertEqual(delegate.call_args.args[0]['_scope_revision'], expected)
                self.assertEqual(saved['outcome']['status'], 'partial')
                self.assertEqual(saved['failed_delegations'][0][1]['status'], 'partial')

    def test_unavailable_tool_returns_existing_child_recovery_without_execution(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(side_effect=[json.dumps({
            'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
            'resumable': True, 'answer': 'Read-back remains', 'outcome': {
                'status': 'partial', 'evidence': ['existing checkout retained'],
                'remaining_work': ['verify the result'], 'errors': []}}), json.dumps({
            'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
            'answer': 'Result verified', 'outcome': {'status': 'completed',
                'evidence': ['fresh read-back'], 'remaining_work': [], 'errors': []}})])
        denied = {'tool_calls': [{'id': 'denied', 'function': {
            'name': 'bash', 'arguments': '{"command":"touch forbidden"}'}}]}
        resume = self.delegate_call()
        resume['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'session_id': child_id, 'task': 'Verify the retained result'})
        with patch('popot_agents.tools.execute_tool') as execute:
            _, state, bodies = self.run_sequence(
                [self.delegate_call(), denied, resume, self.result()], delegate=delegate)
        execute.assert_not_called()
        correction = json.loads(bodies[2]['messages'][-1]['content'])
        self.assertEqual(correction['code'], 'tool_not_available')
        self.assertFalse(correction['executed'])
        self.assertNotIn('bash', correction['available_tools'])
        self.assertIn('delegate_task', correction['available_tools'])
        self.assertEqual(correction['unfinished_children'], [{
            'role': 'qa_engineer', 'session_id': child_id, 'pending': False, 'resumable': True}])
        self.assertIn('session_id', correction['next_step'])
        self.assertIn('not shared', correction['next_step'])
        self.assertEqual(delegate.call_count, 2)
        self.assertEqual(delegate.call_args.args[0]['session_id'], child_id)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_repeated_denied_shell_keeps_permitted_tools_and_child_continuation(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        denied = {'tool_calls': [{'id': 'denied', 'function': {
            'name': 'bash', 'arguments': '{"command":"pwd"}'}}]}
        continuation = self.delegate_call()
        continuation['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'session_id': child_id, 'task': 'Verify the saved checkout'})
        pending = {'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                   'resumable': True, 'answer': 'Check remains', 'outcome': {
                       'status': 'blocked', 'reason': 'non_retryable_tool_input',
                       'evidence': [], 'remaining_work': ['check the current head'], 'errors': []}}
        done = {'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Checked', 'outcome': {'status': 'completed', 'evidence': ['verified current head'],
                                                 'remaining_work': [], 'errors': []}}
        mixed = {'tool_calls': [*denied['tool_calls'], *continuation['tool_calls'],
                                {**denied['tool_calls'][0], 'id': 'denied-again'}]}
        for correction, recovers in ((continuation, True), (mixed, True),
                                     (self.delegate_call(), False), (denied, False),
                                     (self.result(), False)):
            with self.subTest(correction=correction, recovers=recovers):
                delegate = Mock(side_effect=[json.dumps(pending), json.dumps(done)])
                replies = [self.delegate_call(), denied, denied, correction]
                if correction == self.delegate_call():
                    replies.append(denied)
                if correction == self.result():
                    # Pi rejects the unsupported completion once before reporting the blocked child.
                    replies.append(self.result())
                if recovers:
                    replies.append(self.result())
                with patch('popot_agents.tools.execute_tool') as execute:
                    _, state, bodies = self.run_sequence(replies, delegate=delegate)
                self.assertEqual({tool['function']['name'] for tool in bodies[3]['tools']},
                                 {'calculate', 'delegate_task', 'await_tasks'})
                self.assertIn(child_id, json.dumps(bodies[3]['messages']))
                execute.assert_not_called()
                if recovers:
                    self.assertEqual(delegate.call_count, 2)
                    self.assertEqual(delegate.call_args.args[0]['session_id'], child_id)
                    self.assertEqual(state['outcome']['status'], 'completed')
                else:
                    delegate.assert_called_once()
                    reason = 'delegated_task_blocked' if correction == self.result() else 'non_retryable_tool_input'
                    self.assertEqual(state['outcome']['reason'], reason)
                    self.assertEqual(state['outcome']['status'], 'blocked')
                    self.assertTrue(state['failed_delegations'][0][1]['resumable'])

    def test_repeated_denied_shell_allows_explicit_replacement_of_non_resumable_child(self):
        from unittest.mock import Mock

        old, new = 'a' * 16, 'b' * 16
        denied = {'tool_calls': [{'id': 'denied', 'function': {
            'name': 'bash', 'arguments': '{}'}}]}
        replacement = self.delegate_call()
        replacement['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Verify previous effects, then run remaining checks',
            'replaces_session_id': old})
        failed = {'sessionId': old, 'role': 'qa_engineer', 'state': 'TASK_STATE_FAILED',
                  'resumable': False, 'answer': 'Worker unavailable',
                  'outcome': {'status': 'failed', 'evidence': ['check logs retained'],
                              'remaining_work': ['check current head'], 'errors': []}}
        done = {'sessionId': new, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Verified', 'outcome': {'status': 'completed', 'evidence': ['verified current head'],
                                                'remaining_work': [], 'errors': []}}
        for correction in (replacement, self.delegate_call(), denied):
            with self.subTest(correction=correction):
                delegate = Mock(side_effect=[json.dumps(failed), json.dumps(done)])
                replies = [self.delegate_call(), denied, denied, correction]
                if correction == self.delegate_call():
                    replies.append(denied)
                if correction is replacement:
                    replies.append(self.result())
                with patch('popot_agents.tools.execute_tool') as execute:
                    _, state, bodies = self.run_sequence(replies, delegate=delegate,
                        env={'PATH': os.environ['PATH']})
                execute.assert_not_called()
                schemas = {tool['function']['name']: tool['function'] for tool in bodies[3]['tools']}
                self.assertIn('calculate', schemas)
                schema = schemas['delegate_task']
                self.assertNotIn('replaces_session_id', schema['parameters']['required'])
                self.assertNotIn('session_id', schema['parameters']['properties'])
                self.assertEqual(schema['parameters']['properties']['replaces_session_id']['enum'], [old])
                if correction is replacement:
                    self.assertEqual(delegate.call_count, 2)
                    self.assertIn('check logs retained', delegate.call_args.args[0]['task'])
                    self.assertEqual(state['outcome']['status'], 'completed')
                else:
                    delegate.assert_called_once()
                    self.assertEqual(state['outcome']['reason'], 'non_retryable_tool_input')

    def test_bad_arguments_leave_the_next_action_to_the_model(self):
        from tests.test_async_delegation import call
        bad = call('calculate', {'expression': '1+'}, 'bad')
        other = call('utc_time', {}, 'other')
        correct = call('calculate', {'expression': '6*7'}, 'fixed')
        _, state, bodies = self.run_sequence([bad, bad, other, correct, self.result()],
                                             role={'tools': ['utc_time', 'calculate']})
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertNotIn('isError', bodies[3]['messages'][-1]['content'])
        self.assertIn('change', json.loads(bodies[2]['messages'][-1]['content'])['next_step'].lower())
        self.assertIn('42', bodies[4]['messages'][-1]['content'])

    def test_unavailable_tool_repetition_keeps_bounded_guard_and_never_executes(self):
        denied = {'tool_calls': [{'id': 'denied', 'function': {
            'name': 'bash', 'arguments': '{"command":"touch forbidden"}'}}]}
        with patch('popot_agents.tools.execute_tool') as execute:
            _, state, bodies = self.run_sequence([denied, denied, denied])
        execute.assert_not_called()
        correction = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertEqual(correction['code'], 'tool_not_available')
        self.assertNotIn('delegate_task', correction['available_tools'])
        self.assertEqual(correction['unfinished_children'], [])
        self.assertEqual(len(bodies), 3)
        self.assertEqual(state['outcome']['reason'], 'non_retryable_tool_input')

    def test_inspect_multiple_source_ranges_in_one_worker_read(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from popot_agents import tools
        from tests.test_async_delegation import call

        with TemporaryDirectory() as folder, patch.object(tools, 'WORKSPACE_ROOT', Path(folder)):
            (Path(folder) / 'a.py').write_text('one\ntwo\nthree\nfour\n')
            (Path(folder) / 'b.py').write_text('x' * tools.MAX_TOOL_OUTPUT + '\nlast')
            files = [{'path': 'a.py', 'start_line': 2, 'end_line': 3}, {'path': 'missing'},
                     {'path': 'b.py'}]
            with patch.object(tools, '_file_action', wraps=tools._file_action) as actions:
                _, _, bodies = self.run_sequence([call('read_file', {'files': files}), self.result()],
                                                 role={'tools': ['read_file']})
            message = next(m for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'call')
            self.assertLessEqual(len(message['content']), tools.MAX_TOOL_OUTPUT)
            first, missing, last = json.loads(message['content'])['files']
            self.assertEqual(first, {'path': 'a.py', 'start_line': 2, 'lines': ['two', 'three']})
            self.assertEqual(missing['error'], 'FileNotFoundError')
            self.assertTrue(last['truncated'])
            self.assertEqual(sum(c.args[0] == 'read_files' for c in actions.call_args_list), 1)
            extra = tools.execute_tool('read_file', {'files': [
                {'path': 'b.py', 'start_line': 2}, {'path': 'a.py', 'start_line': 9}]}, ['read_file'])
            self.assertEqual([item['lines'] for item in json.loads(extra)['files']], [['last'], []])
            (Path(folder) / 'external').symlink_to(Path(folder).parent)
            for batch in ([], files * 12, [{'path': '\x01' * 255}] * 32, [{'path': 'external/x'}], [{'path': 'a.py', 'start_line': 0}],
                          [{'path': 'a.py', 'end_line': False}], [{'path': 'a.py', 'offset': 1}]):
                with self.assertRaises(tools.ToolInputError):
                    tools.execute_tool('read_file', {'files': batch}, ['read_file'])

    def test_workspace_root_correction_after_outside_path_does_not_block(self):
        from popot_agents import tools
        def read(path, identifier):
            return {'tool_calls': [{'id': identifier, 'function': {
                'name': 'read_file', 'arguments': json.dumps({'path': path})}}]}
        with patch('popot_agents.tools._file_action', return_value='Directory listing:\nspecs/') as action, \
             patch('popot_agents.worker.turn_request.read_repository_context', return_value=''):
            _, state, bodies = self.run_sequence(
                [read('/', 'outside'), read(str(tools.WORKSPACE_ROOT), 'workspace'), self.result()],
                role={'tools': ['read_file']})
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(bodies), 3)
        action.assert_called_once()
        self.assertIn('Directory listing:', bodies[-1]['messages'][-1]['content'])

    def test_unknown_child_id_can_be_corrected_without_poisoning_child_results(self):
        from unittest.mock import Mock
        for child_id in ('0' * 16, 'f' * 16, 'None'):
            with self.subTest(child_id=child_id):
                delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16,
                    'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified',
                    'outcome': {'status': 'completed', 'evidence': ['fresh check'],
                                'remaining_work': [], 'errors': []}}))
                bad = self.delegate_call()
                arguments = json.loads(bad['tool_calls'][0]['function']['arguments'])
                bad['tool_calls'][0]['function']['arguments'] = json.dumps(
                    {**arguments, 'session_id': child_id})
                _, state, bodies = self.run_sequence(
                    [bad, self.delegate_call(), self.result()], delegate=delegate)
                delegate.assert_called_once()
                correction = json.loads(bodies[1]['messages'][-1]['content'])
                self.assertIn('Omit session_id', correction['error'])
                self.assertEqual(correction['code'], 'invalid_child_session')
                self.assertFalse(correction['executed'])
                self.assertEqual(state['failed_delegations'], [])
                self.assertEqual(state['outcome']['status'], 'completed')

    def test_delegate_schema_exposes_only_returned_child_ids(self):
        from unittest.mock import Mock
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16,
            'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified',
            'outcome': {'status': 'completed', 'evidence': ['fresh check'],
                        'remaining_work': [], 'errors': []}}))
        _, _, bodies = self.run_sequence([self.delegate_call(), self.result()], delegate=delegate)
        properties = [next(t for t in body['tools'] if t['function']['name'] == 'delegate_task')
                      ['function']['parameters']['properties'] for body in bodies]
        self.assertNotIn('session_id', properties[0])
        self.assertEqual(properties[1]['session_id']['enum'], ['a' * 16])

    def test_known_child_of_another_role_is_not_submitted_or_recorded_as_failed(self):
        from unittest.mock import Mock
        state = {'messages': [{'role': 'user', 'content': 'Inspect changes'}],
            'outcome': {'status': 'partial'}, 'completed_delegations': {
                'a' * 16: {'role': 'backend_engineer', 'outcome': {'status': 'completed'}}}}
        call = self.delegate_call()
        arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
        call['tool_calls'][0]['function']['arguments'] = json.dumps({**arguments, 'session_id': 'a' * 16})
        delegate = Mock(side_effect=AssertionError('Wrong-role continuation must not be submitted'))
        _, state, bodies = self.run_sequence([call, self.result()], delegate=delegate, state=state,
                                             delegation_roles=('qa_engineer', 'backend_engineer'))
        delegate.assert_not_called()
        correction = json.loads(bodies[-1]['messages'][-1]['content'])
        self.assertIn('selected role', correction['error'])
        self.assertEqual(state['failed_delegations'], [])
        initial, retry = [next(t['function']['parameters']['properties'] for t in body['tools']
                              if t['function']['name'] == 'delegate_task') for body in bodies]
        self.assertEqual(initial['session_id']['enum'], ['a' * 16])
        self.assertEqual(retry['role']['enum'], initial['role']['enum'])
        self.assertEqual(retry['session_id']['enum'], initial['session_id']['enum'])

    def test_wrong_role_session_id_leads_to_an_explicit_replacement(self):
        from unittest.mock import Mock

        review, old, new = 'a' * 16, 'b' * 16, 'c' * 16
        state = {'messages': [{'role': 'user', 'content': 'Verify the requested work'}],
                 'outcome': {'status': 'partial'},
                 'completed_delegations': {review: {'sessionId': review, 'role': 'code_reviewer',
                     'stage': 'pr_readiness', 'outcome': {'status': 'completed', 'evidence': ['PR assessed']}}},
                 'failed_delegations': [[['backend_engineer', 'Run the required tests'], {
                     'session_id': old, 'role': 'backend_engineer', 'resumable': False,
                     'continuation_unavailable': True, 'status': 'blocked',
                     'error': 'Saved sandbox unavailable', 'outcome': {'evidence': ['saved test logs']}}]]}
        invalid = self.delegate_call()
        invalid['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'backend_engineer', 'task': 'Run the remaining tests', 'session_id': review})
        replacement = self.delegate_call()
        replacement['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'backend_engineer', 'task': 'Inspect saved logs and run the remaining tests',
            'replaces_session_id': old})
        delegate = Mock(return_value=json.dumps({'sessionId': new, 'role': 'backend_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Tests passed',
            'outcome': {'status': 'completed', 'evidence': ['tests passed'], 'remaining_work': [], 'errors': []}}))

        _, state, bodies = self.run_sequence([invalid, replacement, self.result(
            'partial', remaining=['Independent verification remains'])], delegate=delegate, state=state,
            delegation_roles=('backend_engineer', 'code_reviewer'),
            env={'PATH': os.environ['PATH']})

        delegate.assert_called_once()
        self.assertIn('saved test logs', delegate.call_args.args[0]['task'])
        self.assertNotIn('session_id', delegate.call_args.args[0])
        self.assertEqual(state['failed_delegations'], [])
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        self.assertIn(review, state['completed_delegations'])
        initial, retry = [next(t['function']['parameters']['properties'] for t in body['tools']
                              if t['function']['name'] == 'delegate_task') for body in bodies[:2]]
        self.assertNotIn('session_id', initial)
        self.assertNotIn('session_id', retry)
        self.assertEqual(retry['replaces_session_id']['enum'], [old])
        error = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertFalse(error['executed'])
        self.assertEqual(error['required_arguments'], {'role': 'backend_engineer', 'replaces_session_id': old})

    @staticmethod
    def write_call(index):
        return {'tool_calls': [{'id': 'write-' + str(index), 'function': {
            'name': 'write_file', 'arguments': json.dumps({
                'path': 'report-' + str(index) + '.md', 'content': 'Status note ' + str(index)})}}]}

    def test_coordinator_can_finish_multiple_distinct_files(self):
        with patch('popot_agents.tools.execute_tool', return_value='wrote report') as write:
            _, state, bodies = self.run_sequence(
                [*[self.write_call(i) for i in range(9)], self.result()],
                role={'_workflow_coordinator': True, 'tools': ['write_file']})
        self.assertEqual([call.args[1]['path'] for call in write.call_args_list],
                         [f'report-{i}.md' for i in range(9)])
        self.assertEqual(len(bodies), 10)
        self.assertTrue(all('tools' in body for body in bodies))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_unchanged_reads_leave_the_model_free_to_report_a_partial_result(self):
        reads = [{'tool_calls': [{'id': f'read-{i}', 'function': {'name': 'read_file',
                   'arguments': '{"path":"settings.py"}'}}]} for i in range(5)]
        with patch('popot_agents.tools.execute_tool', return_value='same file') as read:
            answer, state, bodies = self.run_sequence(
                [*reads[:4], self.result('partial', 'Inspected settings.', ['Edit settings and run tests.'])],
                role={'tools': ['read_file']})
        self.assertEqual(read.call_count, 4)
        self.assertIn('Recent inspections', bodies[-1]['messages'][-1]['content'])
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        self.assertIn('Edit settings and run tests.', state['outcome']['remaining_work'])
        self.assertEqual(answer, 'Inspected settings.')

    def test_unchanged_read_loop_waits_for_pending_child(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_WORKING', 'pending': True,
            'outcome': {'status': 'partial', 'evidence': [], 'errors': [],
                        'remaining_work': ['review in progress']}}))
        reads = [{'tool_calls': [{'id': f'read-{i}', 'function': {'name': 'read_file',
                   'arguments': '{"path":"settings.py"}'}}]} for i in range(4)]
        with patch('popot_agents.tools.execute_tool', return_value='same file') as read:
            _, saved, bodies = self.run_sequence(
                [self.delegate_call(), *reads, self.result('partial', remaining=['Await the review'])],
                delegate=delegate, role={'tools': ['read_file']})
        self.assertEqual(read.call_count, 4)
        self.assertEqual(saved['outcome']['reason'], 'child_pending')
        self.assertEqual(saved['await_tasks'], {'session_ids': [child_id], 'wait_for': 'all'})

    def test_repeated_reads_do_not_stop_after_a_write_or_new_evidence(self):
        def read(index):
            return {'tool_calls': [{'id': f'read-{index}', 'function': {'name': 'read_file',
                     'arguments': '{"path":"settings.py"}'}}]}

        replies = [read(0), read(1), read(2), self.write_call(0), read(3), read(4), read(5),
                   read(6), self.result()]
        with patch('popot_agents.tools.execute_tool', side_effect=[
                'before', 'before', 'before', 'wrote', 'before', 'before', 'before', 'after']):
            _, state, bodies = self.run_sequence(replies, role={'tools': ['read_file', 'write_file']})
        self.assertTrue(all(body.get('tool_choice') != 'none' for body in bodies))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_managed_shell_rounds_supply_a_fresh_clock_without_a_separate_time_call(self):
        from datetime import datetime
        from tests.test_harness_loops import tool_call

        clock = [0]
        def inspect():
            clock[0] += 15
            return {'tool_calls': [tool_call('status', 'bash', {'command': 'git status'})]}

        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0\nclean'):
            _, state, bodies = self.run_sequence([inspect, self.result()], clock=clock,
                role={'tools': ['bash', 'utc_time']}, run_context={'run_id': 'managed'})
        remaining = []
        for body in bodies:
            names = [tool['function']['name'] for tool in body['tools']]
            self.assertIn('bash', names)
            self.assertNotIn('utc_time', names)
            scopes = [m['content'] for m in body['messages'] if '"utc_now"' in (m.get('content') or '')]
            self.assertEqual(len(scopes), 1)
            scope = json.loads(scopes[0].splitlines()[1])
            self.assertIsNotNone(datetime.fromisoformat(scope['utc_now']).tzinfo)
            remaining.append(scope['tool_seconds_remaining'])
        self.assertEqual(remaining[0] - remaining[1], 15)
        self.assertNotIn('utc_now', json.dumps(state['messages']))

    def test_unchanged_ci_polls_across_clock_reads_warn_but_still_fetch_the_new_status(self):
        from tests.test_harness_loops import tool_call

        name = 'mcp__github__pull_request_read'
        schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        args = {'owner': 'team', 'repo': 'project', 'pullNumber': 74, 'method': 'get_check_runs'}
        replies = []
        for i in range(5):
            replies.append({'tool_calls': [tool_call(f'ci-{i}', name, args)]})
            if i < 3:
                replies.append({'tool_calls': [tool_call(f'clock-{i}', 'utc_time', {})]})
        pending = '{"status":"in_progress"}'
        done = '{"status":"completed","conclusion":"success"}'
        with patch.object(mcp_client, 'discover_tools', return_value={name: schema}), \
                patch.object(mcp_client, 'call_tool', side_effect=[pending] * 4 + [done]):
            _, _, bodies = self.run_sequence([*replies, self.result()],
                role={'tools': ['utc_time'], 'mcpServers': {'github': {}}})
        warnings = [i for i, body in enumerate(bodies) if 'Recent inspections' in str(body['messages'])]
        self.assertEqual(warnings, [7])
        self.assertIn('same results', bodies[7]['messages'][-1]['content'])
        self.assertNotIn('backoff', bodies[7]['messages'][-1]['content'])
        self.assertEqual(bodies[-1]['messages'][-1]['content'], done)

    def test_alternating_pr_and_git_head_reads_warn_on_the_same_revision(self):
        name = 'mcp__github__pull_request_read'
        schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        sha = 'a' * 40
        def call(index, tool, args):
            return {'tool_calls': [{'id': f'check-{index}', 'function': {
                'name': tool, 'arguments': json.dumps(args)}}]}

        pr = {'owner': 'team', 'repo': 'project', 'pullNumber': 74, 'method': 'get'}
        replies = [call(0, name, pr), call(1, 'bash', {'command': 'cd checkout && git rev-parse HEAD'}),
                   call(2, name, pr), call(3, 'bash', {'command': 'git -C checkout rev-parse --verify HEAD'}),
                   call(4, name, pr),
                   self.result('partial', 'HEAD unchanged.', ['Inspect the uncovered lines.'])]
        with patch('popot_agents.worker.mcp_client.discover_tools', return_value={name: schema}), \
             patch('popot_agents.worker.mcp_client.call_tool',
                   return_value=json.dumps({'number': 74, 'head': {'sha': sha}})), \
             patch('popot_agents.tools.execute_tool', return_value=f'exit_code=0\n{sha}\n'):
            _, state, bodies = self.run_sequence(replies, role={'tools': ['bash'], 'mcpServers': {'github': {}}})
        self.assertIn('Recent inspections', bodies[-1]['messages'][-1]['content'])
        self.assertEqual(state['outcome']['reason'], 'agent_reported')

    def test_saved_shell_output_paths_do_not_hide_repeated_inspections(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from popot_agents import tools

        with tempfile.TemporaryDirectory() as temp, patch.object(tools, 'WORKSPACE_ROOT', Path(temp)):
            subprocess.run(['git', 'init', '-q', temp], check=True)
            calls = [{'tool_calls': [{'id': str(n), 'function': {
                'name': 'bash', 'arguments': '{"command":"git status --short --untracked-files=no"}'}}]} for n in range(4)]
            _, state, bodies = self.run_sequence([*calls, self.result('partial', remaining=['Edit source'])],
                                                  role={'tools': ['bash']})
            self.assertEqual(len(list((Path(temp) / '.tool-results').glob('*.txt'))), 4)
            self.assertEqual(state['outcome']['reason'], 'agent_reported')
            self.assertIn('Recent inspections', bodies[-1]['messages'][-1]['content'])

    def test_varied_shell_reads_leave_room_for_a_final_report(self):
        commands = [f'cd repo && git rev-parse HEAD && echo "DIRTY=$(git status --short | wc -l)" '
                    f"&& nl -ba verification.py | sed -n '{i},{i + 20}p' && grep -n status checks.py | head"
                    for i in range(1, 16)]
        replies = [{'tool_calls': [{'id': str(i), 'function': {
            'name': 'bash', 'arguments': json.dumps({'command': cmd})}}]} for i, cmd in enumerate(commands)]
        with patch('popot_agents.tools.execute_tool',
                   side_effect=[f'exit_code=0\nDIRTY=0\nline {i}' for i in range(15)]):
            _, state, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual(len(bodies), 16)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertIn('tools', bodies[-1])

        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0'):
            _, state, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['bash']},
                                                 run_context={'run_id': 'managed'})
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(bodies), 16)

        from popot_agents.tools import ToolExecutionError
        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0'), \
             patch('popot_agents.worker.turn_result.export_artifacts', side_effect=ToolExecutionError('dirty')):
            _, state, _ = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'artifact_export_failed')
        self.assertIn('dirty', state['outcome']['errors'])
        self.assertNotIn('handoff_error', state['outcome'])

        failure = ToolExecutionError('Uncommitted edits')
        failure.code = 'artifact_repository_dirty'
        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0'), \
             patch('popot_agents.worker.turn_result.export_artifacts', side_effect=failure):
            _, state, _ = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual(state['outcome']['reason'], 'artifact_export_failed')
        self.assertEqual(state['outcome']['handoff_error'], 'repository_dirty')

    def test_repeated_shell_output_warns_without_parsing_or_blocking_commands(self):
        commands = ["sed -n '1,140p' tests/sample.py", "cat tests/sample.py",
                    "nl -ba tests/sample.py | cut -f2-", "cd tests && sed -n '1,150p' sample.py"]
        replies = [{'tool_calls': [{'id': str(i), 'function': {
            'name': 'bash', 'arguments': json.dumps({'command': cmd})}}]} for i, cmd in enumerate(commands)]
        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0\nclass Sample: pass') as execute:
            _, state, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual(execute.call_count, len(commands))
        self.assertIn('Recent inspections', bodies[-1]['messages'][-1]['content'])
        self.assertIn('tools', bodies[-1])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_new_reads_between_duplicates_do_not_hide_repeated_output(self):
        replies = [{'tool_calls': [{'id': str(i), 'function': {
            'name': 'bash', 'arguments': json.dumps({'command': f"sed -n '1,{i+20}p' file.py"})}}]}
            for i in range(7)]
        results = ['A', 'B', 'A', 'C', 'B', 'D', 'A']
        with patch('popot_agents.tools.execute_tool', side_effect=['exit_code=0\n' + r for r in results]):
            _, _, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual([i for i, body in enumerate(bodies)
                          if 'Recent inspections' in str(body['messages'])], [7])

    def test_bash_inspection_detection_preserves_commands_with_side_effects(self):
        commands = ['git rev-parse HEAD > snapshot', 'git rev-parse HEAD && git add example.py',
                    'git rev-parse HEAD; python fix.py', 'git -c core.pager=custom rev-parse HEAD',
                    'git rev-parse $(touch example.py)', 'git status && git diff --ext-diff']
        replies = [{'tool_calls': [{'id': str(i), 'function': {
            'name': 'bash', 'arguments': json.dumps({'command': cmd})}}]} for i, cmd in enumerate(commands)]
        with patch('popot_agents.tools.execute_tool', return_value='exit_code=0\n') as execute:
            _, state, bodies = self.run_sequence([*replies, self.result()], role={'tools': ['bash']})
        self.assertEqual([call.args[1]['command'] for call in execute.call_args_list], commands)
        self.assertFalse(any('Recent inspections' in str(body['messages']) for body in bodies))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_coordinator_can_inspect_between_file_batches(self):
        read = {'tool_calls': [{'id': 'inspect', 'function': {
            'name': 'read_file', 'arguments': '{"path":"requirements.md"}'}}]}
        with patch('popot_agents.tools.execute_tool', return_value='observed content'):
            _, state, bodies = self.run_sequence(
                [*[self.write_call(i) for i in range(7)], read,
                 *[self.write_call(i) for i in range(7, 14)], self.result()],
                role={'_workflow_coordinator': True, 'tools': ['write_file', 'read_file']})
        self.assertTrue(all('tools' in body for body in bodies))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_coordinator_can_wait_for_child_after_writing_files(self):
        from unittest.mock import Mock
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_WORKING', 'pending': True,
            'outcome': {'status': 'partial', 'reason': 'child_running', 'remaining_work': ['await checks']}}))
        with patch('popot_agents.tools.execute_tool', return_value='wrote report') as write:
            _, state, bodies = self.run_sequence(
                [self.delegate_call(), *[self.write_call(i) for i in range(9)],
                 {'tool_calls': [{'id': 'wait', 'function': {'name': 'await_tasks',
                     'arguments': json.dumps({'session_ids': ['a' * 16], 'wait_for': 'all'})}}]}], delegate=delegate,
                role={'_workflow_coordinator': True, 'tools': ['write_file']})
        self.assertEqual(write.call_count, 9)
        self.assertIn('tools', bodies[-1])
        self.assertEqual(state['outcome']['reason'], 'child_pending')
        self.assertTrue(state['failed_delegations'][0][1]['pending'])
        delegate.assert_called_once()

    def test_implementation_can_write_multiple_files(self):
        for coordinator in (False, True):
            with self.subTest(coordinator=coordinator), \
                 patch('popot_agents.tools.execute_tool', return_value='wrote source'):
                _, state, bodies = self.run_sequence(
                    [*[self.write_call(i) for i in range(10)], self.result()],
                    role={'_workflow_coordinator': coordinator, 'tools': ['write_file', 'bash']})
            self.assertTrue(all('tools' in body for body in bodies))
            self.assertEqual(state['outcome']['status'], 'completed')

    def test_actual_artifacts_survive_completed_report_and_are_not_model_claims(self):
        import hashlib
        artifact = {'name': 'fix.patch', 'content': 'actual patch',
                    'sha256': hashlib.sha256(b'actual patch').hexdigest()}
        report = self.result()
        data = json.loads(report['content'])
        data['artifacts'] = [{'name': 'invented.patch', 'content': 'model claim'}]
        report['content'] = json.dumps(data)
        with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[artifact]):
            _, state, _ = self.run_sequence([report])
        self.assertEqual(state['outcome']['artifacts'], [artifact])

    def test_artifacts_survive_a_later_continuation_with_an_empty_output_directory(self):
        import hashlib
        artifact = {'name': 'fix.patch', 'content': 'actual patch',
                    'sha256': hashlib.sha256(b'actual patch').hexdigest()}
        with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[artifact]):
            _, state, _ = self.run_sequence([self.result('partial', remaining=['review'])])
        with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[]):
            _, state, _ = self.run_sequence([self.result()], state=state)
        self.assertEqual(state['outcome']['artifacts'], [artifact])

    def test_current_artifact_snapshot_replaces_files_moved_out_during_recovery(self):
        import hashlib
        old_content, final_content = 'x' * 16000, 'y' * 16000
        old = {'name': 'research.log', 'content': old_content,
               'sha256': hashlib.sha256(old_content.encode()).hexdigest()}
        final = {'name': 'final.patch', 'content': final_content,
                 'sha256': hashlib.sha256(final_content.encode()).hexdigest()}
        with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[old]):
            _, state, _ = self.run_sequence([self.result('partial', remaining=['finish patch'])])
        with patch('popot_agents.worker.turn_result.export_artifacts', return_value=[final]):
            _, state, _ = self.run_sequence([self.result()], state=state)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['outcome']['artifacts'], [final])

    def test_artifact_export_failure_keeps_a_resumable_checkpoint(self):
        from popot_agents.tools import ToolExecutionError
        with patch('popot_agents.worker.turn_result.export_artifacts',
                   side_effect=ToolExecutionError('export failed')):
            _, state, _ = self.run_sequence([self.result()])
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'artifact_export_failed')
        self.assertTrue(state['messages'])
        self.assertTrue(state['outcome']['remaining_work'])
        recovery = ' '.join(state['outcome']['remaining_work'])
        self.assertNotIn('bytes', recovery)
        self.assertIn('retry', recovery.lower())

    def test_result_contract_supplies_actual_artifact_budget_and_skip_evidence(self):
        from popot_agents.artifacts import MAX_ARTIFACTS
        from popot_agents.runtime_config import RUNTIME
        for budget in (12345, 23456):
            with self.subTest(budget=budget), patch.dict(RUNTIME['limits'], tool_output_chars=budget):
                _, _, bodies = self.run_sequence([self.result()])
            contract = next(message['content'] for message in bodies[0]['messages']
                            if message['role'] == 'system' and 'remaining_work' in message['content'])
            self.assertIn(f'{budget} bytes', contract)
            self.assertIn(f'{MAX_ARTIFACTS} files', contract)
            self.assertIn('/workspace/research', contract)
            self.assertIn('skip reasons', contract)
            self.assertIn('count differences', contract)

    def test_artifact_recovery_reports_budget_and_preserves_specific_error(self):
        from popot_agents.runtime_config import RUNTIME
        from popot_agents.tools import _artifact_failure
        with patch.dict(RUNTIME['limits'], tool_output_chars=12345), \
             patch('popot_agents.worker.turn_result.export_artifacts',
                   side_effect=_artifact_failure('{"artifact_error":"byte_limit","minimum":12346}')) as export:
            _, state, _ = self.run_sequence([self.result()])
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn(str(export.side_effect), state['outcome']['errors'])
        recovery = ' '.join(state['outcome']['remaining_work'])
        self.assertIn('12345 bytes', recovery)
        self.assertIn('/workspace/research', recovery)

    def test_repository_export_recovery_does_not_misdiagnose_a_text_artifact_limit(self):
        from popot_agents.tools import ToolExecutionError
        failure = ToolExecutionError('Repository handoff could not be prepared')
        failure.code = 'artifact_repository_handoff'
        with patch('popot_agents.worker.turn_result.export_artifacts', side_effect=failure):
            _, state, _ = self.run_sequence([self.result()])
        remaining = ' '.join(state['outcome']['remaining_work'])
        self.assertIn('repository', remaining)
        self.assertIn('revision', remaining)
        self.assertNotIn(f"{RUNTIME['limits']['tool_output_chars']} bytes", remaining)

    def test_dirty_repository_recovery_allows_a_failing_partial_checkpoint(self):
        from popot_agents.tools import ToolExecutionError
        failure = ToolExecutionError('Commit tracked changes before handing off the repository')
        failure.code = 'artifact_repository_dirty'
        with patch('popot_agents.worker.turn_result.export_artifacts', side_effect=failure):
            _, state, _ = self.run_sequence([self.result()])
        remaining = ' '.join(state['outcome']['remaining_work'])
        self.assertIn('partial checkpoint', remaining)
        self.assertIn('failing tests', remaining)
        self.assertNotIn(f"{RUNTIME['limits']['tool_output_chars']} bytes", remaining)

    def test_fileless_coordinator_can_choose_artifact_handling(self):
        _, _, bodies = self.run_sequence([self.result()], delegate=lambda: None,
            role={'name': 'tech_lead', '_workflow_coordinator': True, 'tools': []})
        instructions = '\n'.join(message['content'] for message in bodies[0]['messages']
                                 if message['role'] == 'system')
        self.assertNotIn('delegate file-based verification', instructions)
        self.assertIn('Child workspaces are separate', instructions)
        self.assertIn('Verify child claims against receipts', instructions)
        self.assertNotIn('get_chat(', instructions)
        tool_names = {item['function']['name'] for item in bodies[0].get('tools', [])}
        self.assertIn('delegate_task', tool_names)
        self.assertFalse({'bash', 'read_file', 'write_file'} & tool_names)

    def test_new_run_does_not_reuse_previous_run_child_failure(self):
        old_run, new_run = 'a' * 32, 'b' * 32
        old_error = 'old sandbox failed before PR head changed'
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                state = {'messages': [{'role': 'user', 'content': 'old task'},
                                      {'role': 'assistant', 'content': old_error}],
                         'outcome': {'status': 'blocked', 'reason': 'workflow_no_progress'},
                         'failed_delegations': [[['backend_engineer', 'old task'], {
                             'role': 'backend_engineer', 'session_id': 'c' * 16,
                             'status': 'blocked', 'error': old_error, 'pending': False}]],
                         'completed_delegations': {'d' * 16: {'role': 'backend_engineer',
                             'outcome': {'status': 'completed', 'revision': 'a' * 40}}},
                         'tool_evidence': [{'kind': 'checks', 'status': 'passed',
                             'revision': 'a' * 40}]}
                if not legacy:
                    state['run_id'] = old_run
                _, state, bodies = self.run_sequence([self.result()], state=state,
                    role={'name': 'planner', '_workflow_coordinator': True, 'tools': []},
                    run_context={'run_id': new_run, 'authorization': ['Verify the current PR head']})
                self.assertEqual(state['outcome']['status'], 'completed')
                self.assertEqual(state['failed_delegations'], [])
                self.assertEqual(state['completed_delegations'], {})
                self.assertEqual(state['tool_evidence'], [])
                self.assertEqual(state['run_id'], new_run)
                self.assertNotIn(old_error, json.dumps(bodies[0]['messages']))

    def test_same_run_preserves_unfinished_child_for_reconciliation(self):
        run_id = 'a' * 32
        state = {'run_id': run_id,
                 'messages': [{'role': 'user', 'content': 'old task'}],
                 'outcome': {'status': 'partial'},
                 'failed_delegations': [[['qa_engineer', 'verify'], {
                     'role': 'qa_engineer', 'session_id': 'c' * 16,
                     'status': 'partial', 'error': 'tests pending', 'pending': True}]]}
        _, state, _ = self.run_sequence([self.result()], state=state,
            run_context={'run_id': run_id, 'authorization': ['Finish verification']})
        self.assertEqual(state['outcome']['reason'], 'child_pending')
        self.assertEqual(state['failed_delegations'][0][1]['session_id'], 'c' * 16)

    def test_coordinator_keeps_checkpoint_when_claimed_completion_has_no_evidence(self):
        message = self.result()
        report = json.loads(message['content']); report['evidence'] = []
        message['content'] = json.dumps(report)
        _, state, _ = self.run_sequence([message], role={'_workflow_coordinator': True, 'tools': []})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(state['messages'])

    def test_coordinator_needs_verification_evidence_after_implementation(self):
        state = {'messages': [{'role': 'user', 'content': 'Implement a fix'}],
                 'outcome': {'status': 'partial'},
                 'completed_delegations': {'a'*16: {'sessionId': 'a'*16,
                     'role': 'backend_engineer', 'answer': 'Patch ready',
                     'outcome': {'status': 'completed', 'evidence': ['patch'],
                                 'remaining_work': [], 'errors': []}}}}
        _, state, _ = self.run_sequence([self.result()], state=state,
            role={'name': 'planner', '_workflow_coordinator': True, 'tools': []})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'workflow_validation_missing')
        self.assertIn('run_checks', ' '.join(state['outcome']['remaining_work']))

    def test_reviewer_coordinator_counts_own_verified_final_revision(self):
        revision = 'a' * 40
        children = {
            'b' * 16: {'role': 'backend_engineer', 'reportedAt': '2026-11-03T10:00:00Z',
                       'outcome': {'status': 'completed', 'revision': revision,
                                   'evidence': ['implementation committed']}},
            'c' * 16: {'role': 'qa_engineer',
                       'outcome': {'status': 'completed', 'revision': revision,
                                   'evidence': ['regression checks passed']}},
        }
        state = {'messages': [{'role': 'user', 'content': 'Fix and review the PR'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': children,
                 'tool_evidence': [{'kind': 'revision', 'revision': revision, 'status': 'observed'}]}
        _, state, _ = self.run_sequence([self.result()], state=state,
            role={'name': 'code_reviewer', '_workflow_coordinator': True, 'tools': []})
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['outcome']['revision'], revision)

    def test_allowed_specialists_are_options_in_the_tool_schema(self):
        for allowed in (['code_reviewer'], ['qa_engineer'], ['qa_engineer', 'analyst']):
            with self.subTest(allowed=allowed):
                _, _, bodies = self.run_sequence([self.result()], role={'name': 'engineer', 'tools': []},
                    delegate=lambda: None, delegation_roles=allowed)
                schema = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')
                self.assertEqual(schema['parameters']['properties']['role']['enum'], allowed)
                instructions = ' '.join(m['content'] for m in bodies[0]['messages'] if m['role'] == 'system')
                self.assertNotIn('delegate before performing your own full review', instructions)

    def test_verification_owner_does_not_duplicate_an_already_reported_finding(self):
        finding = {'description': 'Missing regression test', 'scope': 'in_scope', 'status': 'open'}
        child = {'role': 'qa_engineer', 'reportedAt': '2026-11-03T10:00:00Z',
                 'outcome': {'status': 'completed', 'evidence': ['checks'],
                             'findings': [finding]}}
        state = {'messages': [{'role': 'user', 'content': 'Verify the PR'}],
                 'outcome': {'status': 'partial'},
                 'completed_delegations': {'c' * 16: child}}
        message = self.result()
        report = json.loads(message['content'])
        report['findings'] = [dict(finding)]
        message['content'] = json.dumps(report)
        _, state, _ = self.run_sequence([message], state=state,
            role={'name': 'code_reviewer', '_workflow_coordinator': True, 'tools': []})
        self.assertEqual(json.dumps(state['outcome']).count('Missing regression test'), 1)

    def run_sequence(self, replies, *, delegate=None, clock=None, timeout=TEST_TURN_SECONDS, role=None, state=None,
                     env=None, run_context=None, delegation_roles=('qa_engineer',), task='Verify the requested work'):
        from ax_local.worker.delegation import make_tools
        bodies = []
        tools = make_tools({'AX_DELEGATION_URL': 'http://fake', 'AX_DELEGATION_TOKEN': 'test',
                            'AX_DELEGATION_ROLES': json.dumps(delegation_roles)}) if delegate else {}
        if delegate:
            tools['delegate_task']['call'] = delegate
        state = {} if state is None else state
        def response(req, **kwargs):
            bodies.append(json.loads(req.data))
            message = replies.pop(0)
            if callable(message):
                message = message()
            choice = {'message': message}
            if isinstance(message, tuple):
                choice['message'], choice['finish_reason'] = message
            return io.BytesIO(json.dumps({'choices': [choice]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake',
                                    'HARNESS_TURN_TIMEOUT_SECONDS': str(timeout), **(env or {})}, clear=True), \
             patch.dict(RUNTIME['workflow'], max_no_progress=2), \
             patch.dict(RUNTIME['model'], final_answer_reserve_seconds=TEST_FINAL_RESERVE_SECONDS,
                        final_answer_reserve_divisor=3), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: clock[0] if clock else 0), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
             redirect_stderr(io.StringIO()):
            answer = run_session(task, role or {'tools': ['calculate']},
                              extra_tools=tools, state=state, run_context=run_context)
        return answer, state, bodies

    @staticmethod
    def result(status='completed', answer='Result verified', remaining=None, errors=None):
        return {'content': json.dumps({'status': status, 'answer': answer,
            'evidence': ['verified tool evidence'], 'remaining_work': remaining or [], 'errors': errors or []})}

    @staticmethod
    def delegate_call():
        return {'tool_calls': [{'id': 'qa', 'function': {'name': 'delegate_task',
            'arguments': json.dumps({'role': 'qa_engineer', 'task': 'Run the required tests'})}}]}

    def test_resuming_refreshes_repository_handoff_in_model_messages(self):
        prefix = 'Native repository handoff: '
        state = {'messages': [{'role': 'system', 'content': 'QA instructions\n' + prefix + 'old SHA\nUse git'},
                              {'role': 'user', 'content': 'Verify the original assignment'}],
                 'outcome': {'status': 'partial'}}
        for revision in ('new SHA', None):
            role = {'instructions': 'QA instructions' + ('\n' + prefix + revision if revision else '')}
            _, state, bodies = self.run_sequence([self.result('partial', remaining=['inspect source'])],
                                                  role=role, state=state)
            messages = bodies[0]['messages']
            system = '\n'.join(m['content'] for m in messages if m['role'] == 'system')
            self.assertIn('QA instructions', system)
            self.assertIn('Use git', system)
            self.assertNotIn('old SHA', system)
            self.assertEqual([s for s in system.splitlines() if s.startswith(prefix)],
                             [prefix + revision] if revision else [])

    def test_explicit_child_wait_yields_without_polling_the_model(self):
        from unittest.mock import Mock
        delegate=Mock(return_value=json.dumps({'sessionId':'a'*16,'role':'qa_engineer',
            'state':'TASK_STATE_WORKING','pending':True,'resumable':False,
            'outcome':{'status':'partial','reason':'child_running','evidence':[],
                       'errors':[],'remaining_work':['await child']}}))
        _,state,bodies=self.run_sequence([self.delegate_call(), {'tool_calls':[{'id':'wait','function':{'name':'await_tasks','arguments':json.dumps({'session_ids':['a'*16]})}}]}],delegate=delegate)
        self.assertEqual(len(bodies),2)
        self.assertEqual(state['outcome']['reason'],'child_pending')
        self.assertTrue(state['failed_delegations'][0][1]['pending'])

    def test_pending_child_does_not_start_memory_summary(self):
        from unittest.mock import Mock
        memory = Mock(enabled=True, dataset='test', warnings=[])
        memory.context.return_value = ''
        delegate = Mock(return_value=json.dumps({'sessionId':'a'*16,'role':'qa_engineer',
            'state':'TASK_STATE_WORKING','pending':True,'outcome':{'status':'partial'}}))
        with patch('popot_agents.worker.pi_session.TurnMemory', return_value=memory):
            self.run_sequence([self.delegate_call(),self.result()], delegate=delegate)
        memory.summary_messages.assert_not_called()

    def test_repeated_bad_file_input_waits_for_existing_children(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_WORKING', 'pending': True,
            'outcome': {'status': 'partial', 'evidence': [], 'errors': [],
                        'remaining_work': ['review in progress']}}))
        def read(path, identifier):
            return {'tool_calls': [{'id': identifier, 'function': {
                'name': 'read_file', 'arguments': json.dumps({'path': path})}}]}
        _, state, bodies = self.run_sequence([
            self.delegate_call(), read('/', 'bad-1'), read('..', 'bad-2'), read('..', 'bad-3'), read('..', 'bad-4')],
            delegate=delegate, role={'tools': ['read_file'], '_workflow_coordinator': True})
        self.assertEqual(len(bodies), 5)
        self.assertEqual(state['outcome']['reason'], 'child_pending')
        self.assertEqual(state['await_tasks'], {'session_ids': [child_id], 'wait_for': 'all'})
        self.assertTrue(state['failed_delegations'][0][1]['pending'])
        self.assertTrue(any('path is outside workspace' in error for error in state['outcome']['errors']))

    def test_repeated_bad_file_input_without_children_still_blocks(self):
        def read(path, identifier):
            return {'tool_calls': [{'id': identifier, 'function': {
                'name': 'read_file', 'arguments': json.dumps({'path': path})}}]}
        _, state, _ = self.run_sequence([read('/', 'bad-1'), read('..', 'bad-2'),
            read('..', 'bad-3'), read('..', 'bad-4')],
            role={'tools': ['read_file']})
        self.assertEqual(state['outcome']['reason'], 'non_retryable_tool_input')

    def test_invalid_revision_batch_can_be_corrected_before_delegating(self):
        from unittest.mock import Mock
        revision = '200e93f97d18b7cef2f5c6c3da5c701cb3f23d73'
        for invalid in (revision.replace('cef', 'ce', 1), 'g' * 40, 123):
            with self.subTest(invalid=invalid):
                def batch(value, label):
                    return {'tool_calls': [{'id': label + str(index), 'function': {
                        'name': 'delegate_task', 'arguments': json.dumps({'role': 'qa_engineer',
                            'task': 'Verify component ' + str(index), 'revision': value})}}
                        for index in range(2)]}
                delegate = Mock(side_effect=[json.dumps({'sessionId': name * 16,
                    'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified',
                    'outcome': {'status': 'completed', 'revision': revision, 'evidence': ['checked'],
                                'remaining_work': [], 'errors': []}}) for name in ('a', 'b')])
                with patch('popot_agents.progress.trace_event') as trace:
                    _, state, bodies = self.run_sequence([
                        batch(invalid, 'bad'), batch(revision, 'corrected'), self.result()], delegate=delegate)
                self.assertEqual(state['outcome']['status'], 'completed')
                self.assertEqual(len(bodies), 3)
                self.assertEqual(delegate.call_count, 2)
                for call in delegate.call_args_list:
                    self.assertEqual(call.args[0]['_scope_revision'], revision)
                    self.assertNotIn('revision', call.args[0])
                errors = [json.loads(message['content']) for message in bodies[1]['messages']
                          if message['role'] == 'tool']
                self.assertEqual(len(errors), 2)
                self.assertTrue(all(item['isError'] and '40' in item['error'] for item in errors))
                rejected = [call.kwargs for call in trace.call_args_list
                            if call.args[0] == 'tool_error' and call.kwargs.get('name') == 'delegate_task']
                self.assertEqual(len(rejected), 2)
                self.assertTrue(all('revision' in item['arguments']['argument_keys'] for item in rejected))

    def test_invalid_revision_batches_still_block_after_an_opportunity_to_correct(self):
        from unittest.mock import Mock
        delegate = Mock(side_effect=AssertionError('Invalid revisions must not execute children'))
        replies = [{'tool_calls': [{'id': str(round_number) + str(index), 'function': {
            'name': 'delegate_task', 'arguments': json.dumps({'role': 'qa_engineer',
                'task': 'Verify component ' + str(index), 'revision': 'c' * 39})}}
            for index in range(2)]} for round_number in range(3)]
        _, state, bodies = self.run_sequence(replies, delegate=delegate)
        self.assertEqual(len(bodies), 3)
        self.assertEqual(state['outcome']['reason'], 'non_retryable_tool_input')
        delegate.assert_not_called()

    def test_explicitly_non_retryable_input_still_blocks_in_the_first_round(self):
        from popot_agents.tools import ToolInputError
        failure = ToolInputError('Structural input is invalid')
        failure.retryable, failure.code = False, 'invalid_input'
        call = {'tool_calls': [{'id': 'invalid', 'function': {
            'name': 'calculate', 'arguments': '{"expression":"1+1"}'}}]}
        with patch('popot_agents.tools.execute_tool', side_effect=failure):
            _, state, bodies = self.run_sequence([call])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['reason'], 'non_retryable_tool_input')

    def test_follow_up_push_guidance_survives_the_one_time_approval(self):
        from tests.test_harness_loops import tool_call
        root, owner = 'a' * 16, 'b' * 16
        push = {'repo': 'example/app', 'target': 'topic', 'sha': '1' * 40}
        context = {'root_session_id': root, 'publication_owner': owner, 'publication_journal': True,
                   'last_confirmed_push': push, 'approved_publications': [dict(push, sha='2' * 40)]}
        for sid in (root, owner, 'c' * 16):
            with self.subTest(session=sid):
                step = {'tool_calls': [tool_call('calc', 'calculate', {'expression': '1+1'})]}
                _, _, bodies = self.run_sequence([step, self.result()], run_context=dict(context, session_id=sid))
                self.assertEqual(len(bodies), 2)
                for i, body in enumerate(bodies):
                    scope = next(m['content'] for m in body['messages'] if m['role'] == 'system'
                                 and m['content'].startswith('Current server-delivered task scope'))
                    self.assertEqual('approved_publications' in scope, i == 0)
                    self.assertEqual(push['sha'] in scope, sid in (root, owner))
                    self.assertEqual('Never ask_user for push approval' in scope, sid in (root, owner))

    def test_resumed_worker_sees_only_the_current_verification_owner(self):
        state = {}
        for owner in ('b' * 16, 'a' * 16):
            _, state, bodies = self.run_sequence([self.result('partial', remaining=['Await checks'])], state=state,
                run_context={'session_id': 'a' * 16, 'verification_owner': owner})
            messages = [m['content'] for m in bodies[0]['messages'] if m.get('role') == 'system'
                        and m['content'].startswith('Server-designated verification owner:')]
            self.assertEqual(len(messages), 1)
            self.assertIn(owner, messages[0])
            self.assertEqual('clean run_checks evidence' in messages[0], owner == 'a' * 16)

    def test_resumed_coordinator_sees_only_the_current_publication_owner(self):
        state = {}
        for owner in (None, 'b' * 16, 'c' * 16):
            _, state, bodies = self.run_sequence([self.result('partial', remaining=['Await checks'])], state=state,
                run_context={'publication_owner': owner, 'session_id': 'a' * 16, 'verification_owner': 'a' * 16})
            messages = [m['content'] for m in bodies[0]['messages'] if m.get('role') == 'system'
                        and m['content'].startswith('Server-designated branch integration/publication owner:')]
            self.assertEqual(len(messages), 1)
            self.assertIn(owner or 'not assigned yet', messages[0])

    def test_unassigned_publication_owner_prompt_explains_child_assignment(self):
        _, _, bodies = self.run_sequence([self.result()], run_context={
            'publication_owner': None, 'session_id': 'a' * 16})
        instructions = ' '.join(message['content'] for message in bodies[0]['messages']
                                if message['role'] == 'system')
        self.assertIn('integration_owner=true', instructions)

    def test_missing_batch_arguments_does_not_discard_success(self):
        calls = [{'id': 'ok', 'function': {'name': 'calculate', 'arguments': '{"expression":"1+1"}'}},
                 {'id': 'bad', 'function': {'name': 'calculate'}}]
        _, state, bodies = self.run_sequence([{'tool_calls': calls}, self.result()])
        replies = [m for m in bodies[-1]['messages'] if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in replies], ['ok', 'bad'])
        self.assertTrue(json.loads(replies[-1]['content'])['isError'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_contract_outage_during_intervention_preserves_effects(self):
        from popot_agents.worker.model_transport import _NetworkOffline, _ModelRequestError
        from popot_agents.worker.task_contract import ContractError
        comment = {'id': 'a' * 32, 'message': 'return artifacts/x.txt'}
        first = {'tool_calls': [{'id': 'calc', 'function': {
            'name': 'calculate', 'arguments': '{"expression":"1+1"}'}}]}
        for cause, reason in [(_NetworkOffline(), 'waiting_for_network'),
                              (_ModelRequestError('limited', retryable=True, http_status=429), 'model_rate_limited')]:
            error = ContractError('Task criteria unavailable.')
            error.__cause__ = cause
            with self.subTest(reason=reason), patch('popot_agents.worker.pi_session._pending_interventions',
                    side_effect=[[], [comment]]), patch('popot_agents.worker.pi_session.model_contract', side_effect=error):
                _, state, _ = self.run_sequence([first], run_context={'run_id': 'r', 'network_recovery': True})
                self.assertEqual(state['outcome']['reason'], reason)
                self.assertTrue(any(m.get('tool_call_id') == 'calc' for m in state['messages']))
                self.assertNotIn(comment['id'], state['included_intervention_ids'])
                self.assertNotIn(comment['message'], str(state['messages']))

    def test_comment_is_included_before_next_model_request(self):
        comment = {'id': 'c' * 32, 'message': 'Check the new API contract', 'status': 'queued'}
        first = {'tool_calls': [{'id': 'calc', 'function': {
            'name': 'calculate', 'arguments': json.dumps({'expression': '1+1'})}}]}
        with patch('popot_agents.worker.pi_session._pending_interventions',
                   side_effect=[[], [comment]]):
            _, state, bodies = self.run_sequence([first, self.result()],
                                                 role={'tools': ['calculate']})
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['intervention_ids'], [comment['id']])
        self.assertTrue(any(item['role'] == 'user' and item['content'] == comment['message']
                            for item in bodies[1]['messages']))

    def test_delivered_comment_survives_resume_and_native_child_scope(self):
        from unittest.mock import Mock
        comment = {'id': 'c' * 32, 'message': 'Require 100% coverage and zero issues'}
        context = {'run_id': 'r', 'authorization': ['Verify the pull request']}
        with patch('popot_agents.worker.pi_session._pending_interventions', return_value=[comment]):
            _, state, _ = self.run_sequence([self.result('partial', remaining=['verify'])],
                                           run_context=context)
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'verified', 'outcome': {
                'status': 'completed', 'evidence': ['checked'], 'errors': [], 'remaining_work': []}}))
        with patch('popot_agents.worker.pi_session._pending_interventions', return_value=[]):
            self.run_sequence([self.delegate_call(), self.result()], state=state,
                              delegate=delegate, run_context=context)
        assignment = delegate.call_args.args[0]
        self.assertEqual(assignment['task'].count(comment['message']), 1)
        self.assertEqual(assignment['_scope_assignment'].count(comment['message']), 1)

    def test_verification_handoff_shares_only_checks_for_requested_revision(self):
        from unittest.mock import Mock
        from popot_agents.work_evidence import observe_tool_result
        check = observe_tool_result('run_checks', {'command': ['python3', '-m', 'unittest']},
            json.dumps({'exit_code': 0, 'summary': 'Ran 7 tests in 1s\nOK', 'dirty': 0, 'dirty_after': 0,
                        'revision': 'a'*40, 'revision_after': 'a'*40}), 'good-check')
        other = {**check, 'revision':'b'*40, 'command':'WRONG_REV_CHECK'}
        state = {'messages':[{'role':'user','content':'Verify same revision'}],
            'outcome':{'status':'partial'}, 'completed_delegations':{
                'd'*16:{'sessionId':'d'*16,'role':'qa_engineer','outcome':{'checks':[check,other]}}}}
        delegate = Mock(return_value=json.dumps({'sessionId':'c'*16,'role':'qa_engineer',
            'state':'TASK_STATE_COMPLETED','answer':'Verified', 'outcome':{
                'status':'completed','evidence':['checked'],'errors':[],'remaining_work':[]}}))
        call = self.delegate_call()
        args = json.loads(call['tool_calls'][0]['function']['arguments'])
        args['revision'] = 'a'*40
        call['tool_calls'][0]['function']['arguments'] = json.dumps(args)
        self.run_sequence([call,self.result()], delegate=delegate, state=state)
        handed = delegate.call_args.args[0]
        self.assertNotIn('revision', handed)
        self.assertIn('Target revision: '+'a'*40, handed['task'])
        self.assertIn('good-check', handed['task'])
        self.assertNotIn('WRONG_REV_CHECK', handed['task'])

    def test_verification_handoff_reuses_the_current_clean_checkout_without_a_pr(self):
        from unittest.mock import Mock
        revision = 'a' * 40
        command = ['python3', '-m', 'unittest']
        checks = {'tool_calls': [{'id': 'checked', 'function': {'name': 'run_checks',
                'arguments': json.dumps({'command': command})}}]}
        delegate = Mock(return_value=json.dumps({'sessionId': 'c' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified', 'outcome': {
                'status': 'completed', 'evidence': ['checked'], 'revision': revision,
                'errors': [], 'remaining_work': []}}))
        output = json.dumps({'exit_code': 0, 'summary': 'Ran 7 tests in 1s\nOK', 'dirty': 0, 'dirty_after': 0,
                             'revision': revision, 'revision_after': revision})
        with patch('popot_agents.tools.execute_tool', return_value=output):
            self.run_sequence([checks, self.delegate_call(), self.result()], delegate=delegate, role={'tools': ['run_checks']})
        handed = delegate.call_args.args[0]
        self.assertEqual(handed['_scope_revision'], revision)
        self.assertIn('Matching tool-observed checks', handed['task'])
        self.assertIn('"callId": "checked"', handed['task'])

    def test_partial_parent_result_finishes_without_forcing_another_child_run(self):
        from unittest.mock import Mock
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True,
            'answer': 'Old nested answer.\nIncomplete subtasks:\nPrevious child answer:\n' + 'noise '*1000,
            'outcome': {'status': 'partial', 'evidence': ['review-123 published'],
                        'remaining_work': ['run integration tests'], 'errors': []}}))
        answer, state, bodies = self.run_sequence([self.delegate_call(),
            self.result('partial', 'Published review-123; integration tests remain.', ['run integration tests'])],
            delegate=delegate)
        self.assertEqual(len(bodies), 2)
        delegate.assert_called_once()
        self.assertIn('Published review-123', answer)
        self.assertNotIn('Previous child answer', answer)
        self.assertLess(len(answer), 1800)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('review-123 published', state['outcome']['evidence'])
        self.assertEqual(state['outcome']['remaining_work'], ['run integration tests'])
        self.assertIn('noise', state['failed_delegations'][0][1]['answer'])

    def test_blank_result_items_are_not_unfinished_requirements(self):
        answer, state, _ = self.run_sequence([
            self.result(remaining=['', '  '], errors=['\n'])])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['outcome']['remaining_work'], [])
        self.assertEqual(state['outcome']['errors'], [])

    def test_explicit_partial_is_never_promoted_by_cleaning_empty_items(self):
        _, state, _ = self.run_sequence([self.result('partial', remaining=[''], errors=[' '])])
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['errors'], [])
        self.assertTrue(all(item.strip() for item in state['outcome']['remaining_work']))
        self.assertTrue(state['outcome']['remaining_work'])

    def test_resumed_user_update_already_in_scope_is_not_repeated_in_the_handoff(self):
        from unittest.mock import Mock
        context = {'run_id': 'run-scope', 'authorization': ['Resume scope marker']}
        state = {'run_id': 'run-scope',
                 'messages': [{'role': 'user', 'content': 'Verify the requested work'}],
                 'outcome': {'status': 'partial', 'remaining_work': ['finish']},
                 'user_updates': {'1': 'Resume scope marker'}}
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'verified', 'outcome': {
                'status': 'completed', 'evidence': ['checked'], 'errors': [], 'remaining_work': []}}))
        _, state, _ = self.run_sequence([self.delegate_call(), self.result()], state=state,
                                       delegate=delegate, run_context=context)
        assignment = delegate.call_args.args[0]
        self.assertEqual(assignment['task'].count('Resume scope marker'), 1)
        self.assertEqual(list(state['user_updates'].values()), ['Resume scope marker'])

    def test_resume_does_not_redeliver_an_intervention_already_in_the_checkpoint(self):
        from unittest.mock import Mock
        comment = {'id': 'intervention-1', 'message': 'Please also verify the docs'}
        context = {'run_id': 'r', 'authorization': ['Verify the pull request']}
        with patch('popot_agents.worker.pi_session._pending_interventions', return_value=[comment]):
            _, state, _ = self.run_sequence([self.result('partial', remaining=['verify'])],
                                           run_context=context)
        self.assertEqual(state['intervention_ids'], ['intervention-1'])
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'verified', 'outcome': {
                'status': 'completed', 'evidence': ['checked'], 'errors': [], 'remaining_work': []}}))
        with patch('popot_agents.worker.pi_session._pending_interventions', return_value=[comment]):
            _, resumed, _ = self.run_sequence([self.delegate_call(), self.result()], state=state,
                                             delegate=delegate, run_context=context)
        assignment = delegate.call_args.args[0]
        self.assertEqual(assignment['task'].count(comment['message']), 1)
        self.assertEqual(assignment['_scope_assignment'].count(comment['message']), 1)
        self.assertEqual(resumed['intervention_ids'], ['intervention-1'])

    def test_short_remaining_budget_uses_final_response_in_long_and_resumed_turns(self):
        for timeout, elapsed in ((900, 774), (35, 20)):
            with self.subTest(timeout=timeout):
                clock = [0]
                def first():
                    clock[0] = elapsed
                    return {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                            'arguments': '{"expression":"2+2"}'}}]}
                _, state, bodies = self.run_sequence([first, self.result(answer='4')],
                                                     clock=clock, timeout=timeout)
                self.assertEqual(bodies[-1].get('tool_choice'), 'none')
                self.assertEqual(state['outcome']['status'], 'completed')

    def test_delegate_is_not_launched_with_less_than_a_minute_of_work_budget(self):
        from unittest.mock import Mock
        clock = [0]
        def first():
            clock[0] = TEST_TURN_SECONDS - TEST_FINAL_RESERVE_SECONDS - 40
            return self.delegate_call()
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
                         'state': 'TASK_STATE_COMPLETED', 'answer': 'done'}))
        _, state, bodies = self.run_sequence([first, self.result('partial', remaining=['run tests'])],
                                             delegate=delegate, clock=clock)
        delegate.assert_not_called()
        error = json.loads(bodies[-1]['messages'][-1]['content'])
        self.assertIn('60 seconds', error['error'])
        self.assertEqual(len(state['failed_delegations']), 1)
        self.assertIsNone(state['failed_delegations'][0][1]['session_id'])

    def test_refused_child_cannot_be_reported_as_completed(self):
        from unittest.mock import Mock
        clock = [0]
        def first():
            clock[0] = TEST_TURN_SECONDS - TEST_FINAL_RESERVE_SECONDS - 40
            return self.delegate_call()
        delegate = Mock(return_value='{}')
        answer, state, _ = self.run_sequence([first, self.result(answer='All tests passed')],
                                             delegate=delegate, clock=clock)
        delegate.assert_not_called()
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertNotIn('All tests passed', answer)

    def test_repeated_invalid_final_output_stops_after_one_correction(self):
        answer, state, bodies = self.run_sequence([
            {'content': 'Published review-123, but this is not the required JSON.'},
            {'content': 'Still not JSON.'}])
        self.assertEqual(len(bodies), 2)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('invalid final result', state['outcome']['errors'][0])

    def test_repeated_premature_completion_does_not_loop_until_budget_exhaustion(self):
        from unittest.mock import Mock
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'Tests still pending',
            'outcome': {'status': 'partial', 'evidence': [], 'remaining_work': ['run tests'], 'errors': []}}))
        answer, state, bodies = self.run_sequence([
            self.delegate_call(), self.result(answer='All done'), self.result(answer='All done')],
            delegate=delegate)
        self.assertEqual(len(bodies), 3)
        delegate.assert_called_once()
        self.assertNotIn('All done', answer)
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_refused_continuation_preserves_resumable_child_and_original_evidence(self):
        from unittest.mock import Mock
        clock = [0]
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'Read-back remains',
            'outcome': {'status': 'partial', 'evidence': ['review-123 may be published'],
                        'remaining_work': ['verify review-123'], 'errors': []}}))
        def resume():
            clock[0] = 740
            call = self.delegate_call()
            call['tool_calls'][0]['function']['arguments'] = json.dumps({
                'role': 'qa_engineer', 'task': 'Verify existing review-123', 'session_id': 'a'*16})
            return call
        _, state, _ = self.run_sequence([self.delegate_call(), resume,
            self.result('partial', remaining=['verify review-123'])], delegate=delegate, clock=clock)
        delegate.assert_called_once()
        failure = state['failed_delegations'][0][1]
        self.assertTrue(failure['resumable'])
        self.assertEqual(failure['session_id'], 'a'*16)
        self.assertIn('review-123 may be published', state['outcome']['evidence'])

    def test_no_progress_child_requires_reconciliation_in_its_saved_session(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'No new evidence',
            'outcome': {'status': 'blocked', 'reason': 'workflow_no_progress',
                        'evidence': ['commit may exist'], 'remaining_work': ['verify remote head'],
                        'errors': []}}))
        _, state, bodies = self.run_sequence([self.delegate_call(), self.delegate_call(),
            self.result('partial', remaining=['verify remote head'])], delegate=delegate)
        delegate.assert_called_once()
        tool_result = json.loads(bodies[-1]['messages'][-1]['content'])
        self.assertIn(child_id, tool_result['error'])
        self.assertIn('reconcile', tool_result['error'].lower())
        self.assertEqual(tool_result['code'], 'child_continuation_required')
        self.assertFalse(tool_result['executed'])
        self.assertEqual(tool_result['required_arguments'], {'role': 'qa_engineer', 'session_id': child_id})
        self.assertTrue(state['failed_delegations'][0][1]['resumable'])

    def test_corrective_child_assignment_receives_prior_result_by_session_id(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(side_effect=[
            json.dumps({'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'resumable': True, 'answer': 'Read-back remains', 'outcome': {
                    'status': 'blocked', 'reason': 'non_retryable_tool_input',
                    'evidence': ['previous remote effects may exist'],
                    'remaining_work': ['check remote head'], 'errors': []}}),
            json.dumps({'sessionId': child_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Remote head verified', 'outcome': {
                    'status': 'completed', 'evidence': ['remote head verified'],
                    'remaining_work': [], 'errors': []}})])
        continuation = self.delegate_call()
        continuation['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Read the correct remote head', 'session_id': child_id})
        _, state, _ = self.run_sequence([self.delegate_call(), continuation, self.result()], delegate=delegate)
        self.assertEqual(delegate.call_args.args[0]['session_id'], child_id)
        self.assertIn('previous remote effects may exist', delegate.call_args.args[0]['task'])
        self.assertEqual(state['failed_delegations'], [])

    def test_large_saved_child_report_does_not_block_continuation(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        artifact = {'name': 'report.txt', 'content': 'detail ' * 9000}
        state = {'messages': [{'role': 'user', 'content': 'Resume verification'}],
            'outcome': {'status': 'blocked'}, 'failed_delegations': [[['qa_engineer', 'Verify'], {
                'role': 'qa_engineer', 'session_id': child_id, 'resumable': True, 'status': 'blocked',
                'outcome': {'status': 'blocked', 'reason': 'non_retryable_tool_input',
                            'evidence': ['A review may already exist'], 'artifacts': [artifact]}}]]}
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Head verified', 'outcome': {
                'status': 'completed', 'evidence': ['verified existing head'],
                'remaining_work': [], 'errors': []}}))
        assignment = 'Verify the existing remote head'
        continuation = self.delegate_call()
        continuation['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': assignment, 'session_id': child_id})
        _, state, _ = self.run_sequence([continuation, self.result()], delegate=delegate, state=state,
            run_context={'authorization': ['Do not push.'], 'assignments': ['Use read-only verification.']})
        delegate.assert_called_once()
        submitted = delegate.call_args.args[0]
        self.assertEqual(submitted['session_id'], child_id)
        self.assertIn(assignment, submitted['task'])
        self.assertIn('Do not push.', submitted['task'])
        self.assertIn('Use read-only verification.', submitted['task'])
        self.assertIn('A review may already exist', submitted['task'])
        self.assertNotIn(artifact['content'], submitted['task'])
        self.assertLessEqual(len(submitted['task']), RUNTIME['limits']['message_chars'])
        self.assertEqual(state['failed_delegations'], [])

    def test_implementation_can_run_full_suite_with_either_tool(self):
        def call(name, arguments):
            return {'tool_calls': [{'id': name, 'function': {
                'name': name, 'arguments': json.dumps(arguments)}}]}

        full = ['python', '-m', 'coverage', 'run', '-m', 'pytest', '-q']
        with patch('popot_agents.worker.turn_request.read_repository_context', return_value=None), \
             patch('popot_agents.tools.execute_tool', return_value='{}') as execute:
            self.run_sequence([
                call('bash', {'command': 'cd repo && ' + ' '.join(full)}),
                call('run_checks', {'directory': 'repo', 'command': full}),
                self.result('partial', remaining=['Verify the commit'])],
                role={'_ax_role': 'backend_engineer', 'tools': ['bash', 'run_checks'],
                      'permissions': {'shell': True}}, run_context={'authorization': ['Fix the tests.']})
        self.assertEqual([c.args[:2] for c in execute.call_args_list], [
            ('bash', {'command': 'cd repo && ' + ' '.join(full)}),
            ('run_checks', {'directory': 'repo', 'command': full}),
        ])

    def test_terminal_worker_failure_does_not_repeat_coordinator_turn(self):
        from unittest.mock import Mock
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
            'state': 'TASK_STATE_FAILED', 'isError': True, 'resumable': False,
            'error': 'AX worker connection reset; reconcile external effects before retrying',
            'outcome': {'status': 'failed', 'reason': 'worker_transport_interrupted',
                        'evidence': [], 'remaining_work': [], 'errors': []}}))
        _, state, bodies = self.run_sequence([self.delegate_call(), self.result()], delegate=delegate,
            role={'name': 'planner', '_workflow_coordinator': True, 'tools': []})
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertIn(child_id, state['messages'][-1]['content'])
        self.assertEqual(len(bodies), 2)

    def test_expired_sandbox_requires_explicit_replacement_after_resuming(self):
        from copy import deepcopy
        from unittest.mock import Mock
        old, new = 'a' * 16, 'b' * 16
        assignment = 'Run the required tests'
        run_id = 'saved-workflow'
        state = {'run_id': run_id, 'messages': [{'role': 'user', 'content': assignment}],
                 'outcome': {'status': 'blocked'}, 'failed_delegations': [
                     [['qa_engineer', assignment], {
                         'session_id': old, 'role': 'qa_engineer', 'resumable': True,
                         'status': 'blocked', 'error': 'Child returned incomplete work',
                         'outcome': {'status': 'blocked',
                             'evidence': ['remote changes may exist'],
                             'remaining_work': ['verify remote head'], 'errors': []}}]]}
        delegate = Mock(return_value=json.dumps({'sessionId': new, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Remote head verified',
            'outcome': {'status': 'completed', 'evidence': ['remote head verified'],
                        'remaining_work': [], 'errors': []}}))
        stale_continuation = self.delegate_call()
        stale_continuation['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Resume tests', 'session_id': old})
        replacement = self.delegate_call()
        replacement['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Verify remote effects before continuing', 'replaces_session_id': old})
        for call in (self.delegate_call(), stale_continuation):
            with self.subTest(arguments=call['tool_calls'][0]['function']['arguments']):
                delegate.reset_mock()
                _, saved, bodies = self.run_sequence([call, replacement, self.result()], delegate=delegate,
                    state=deepcopy(state), run_context={'run_id': run_id, 'available_child_sessions': []})
                self.assertTrue(any(message['role'] == 'system'
                                    and 'replaces_session_id' in message['content'] and old in message['content']
                                    for message in bodies[0]['messages']))
                result = next(json.loads(message['content']) for message in reversed(bodies[1]['messages'])
                              if message['role'] == 'tool')
                self.assertEqual(result['code'], 'child_replacement_required')
                self.assertEqual(result['required_arguments'], {'role': 'qa_engineer', 'replaces_session_id': old})
                self.assertFalse(result['executed'])
                delegate.assert_called_once()
                self.assertIn('remote changes may exist', delegate.call_args.args[0]['task'])
                self.assertEqual(saved['failed_delegations'], [])
        delegate.reset_mock()
        _, saved, _ = self.run_sequence([self.delegate_call()] * 3, delegate=delegate,
            state=deepcopy(state), run_context={'run_id': run_id, 'available_child_sessions': [old]})
        delegate.assert_not_called()
        self.assertTrue(saved['failed_delegations'][0][1]['resumable'])
        other = 'c' * 16
        state['failed_delegations'].append([['qa_engineer', 'Check a different ref'], {
            **state['failed_delegations'][0][1], 'session_id': other}])
        ambiguous = self.delegate_call()
        ambiguous['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Try something new'})
        _, _, bodies = self.run_sequence([ambiguous, self.result('partial')], delegate=delegate,
            state=state, run_context={'run_id': run_id, 'available_child_sessions': []})
        result = next(json.loads(message['content']) for message in reversed(bodies[1]['messages'])
                      if message['role'] == 'tool')
        self.assertFalse(result['executed'])
        self.assertEqual(result['replacement_candidates'], [
            {'role': 'qa_engineer', 'replaces_session_id': sid} for sid in (old, other)])
        delegate.assert_not_called()

    def test_lost_child_sandbox_allows_explicit_replacement_after_reconciliation(self):
        from unittest.mock import Mock
        old, new = 'a' * 16, 'b' * 16
        delegate = Mock(side_effect=[
            json.dumps({'sessionId': old, 'role': 'qa_engineer',
                'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'Read-back pending',
                'outcome': {'status': 'partial', 'evidence': ['commit may exist'],
                            'remaining_work': ['verify remote head'], 'errors': []}}),
            json.dumps({'sessionId': old, 'role': 'qa_engineer', 'isError': True,
                        'error': 'continuation sandbox is unavailable; reconcile before replacement'}),
            json.dumps({'sessionId': new, 'role': 'qa_engineer',
                'state': 'TASK_STATE_COMPLETED', 'answer': 'Remote head verified',
                'outcome': {'status': 'completed', 'evidence': ['remote head verified'],
                            'remaining_work': [], 'errors': []}}),
        ])
        continuation = self.delegate_call()
        continuation['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Reconcile remote head', 'session_id': old})
        replacement = self.delegate_call()
        replacement['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Verify remaining checks', 'replaces_session_id': old})
        _, state, _ = self.run_sequence([self.delegate_call(), continuation, replacement,
            self.result()], delegate=delegate)
        self.assertEqual(delegate.call_count, 3)
        self.assertEqual(state['failed_delegations'], [])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertIn('commit may exist', delegate.call_args.args[0]['task'])

    def test_completed_child_is_not_resumed_to_request_another_summary(self):
        from unittest.mock import Mock
        done = {'sessionId': 'a'*16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Tests verified, report: artifact-123', 'outcome': {'status': 'completed',
                'evidence': ['artifact-123'], 'remaining_work': [], 'errors': []}}
        delegate = Mock(return_value=json.dumps(done))
        resume = self.delegate_call()
        resume['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Confirm your final summary', 'session_id': 'a'*16})
        _, state, bodies = self.run_sequence([self.delegate_call(), resume, self.result()], delegate=delegate)
        delegate.assert_called_once()
        reused = json.loads(bodies[-1]['messages'][-1]['content'])
        self.assertTrue(reused['continuation_skipped'])
        self.assertEqual(reused['answer'], done['answer'])
        self.assertIn('no new work', reused['notice'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_cached_replacement_reconciles_only_an_explicitly_selected_failed_assignment(self):
        from unittest.mock import Mock
        old, new, revision = 'a' * 16, 'b' * 16, 'c' * 40
        task = 'Verify the artifact'
        for case in ('explicit', 'submission', 'submission_legacy', 'unrelated', 'no_evidence', 'wrong_revision',
                     'resumable', 'resumable_same_task', 'pending'):
            with self.subTest(case=case):
                submission = case.startswith('submission')
                accepted = case == 'explicit' or submission
                failure = {'role': 'qa_engineer', 'session_id': None if submission else old,
                    'pending': case == 'pending', 'resumable': case.startswith('resumable'), 'status': 'incomplete',
                    'error': 'Earlier attempt did not complete', 'outcome': {}}
                done = {'sessionId': new, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                    'answer': 'Artifact verified', 'outcome': {'status': 'completed',
                        'revision': 'd' * 40 if case == 'wrong_revision' else revision,
                        'evidence': [] if case == 'no_evidence' else ['artifact read-back'],
                        'remaining_work': [], 'errors': []}}
                state = {'messages': [{'role': 'user', 'content': 'Verify the requested work'}],
                    'outcome': {'status': 'partial'}, 'completed_delegations': {new: done},
                    'failed_delegations': [[['qa_engineer', task + '\nTarget revision: ' + revision
                                            if case == 'submission_legacy' else task], failure]]}
                arguments = {'role': 'qa_engineer', 'task': task if submission or case == 'resumable_same_task' else 'Reconcile read-back',
                             'session_id': new, 'revision': revision}
                if not submission and case not in ('unrelated', 'resumable_same_task'):
                    arguments['replaces_session_id'] = old
                call = {'tool_calls': [{'id': 'reconcile', 'function': {'name': 'delegate_task',
                    'arguments': json.dumps(arguments)}}]}
                delegate = Mock(side_effect=AssertionError('Cached reconciliation must not execute a child'))
                _, state, _ = self.run_sequence([call, self.result(
                    'completed' if accepted else 'partial', remaining=[] if accepted else ['verify remaining work'])],
                    delegate=delegate, state=state)
                delegate.assert_not_called()
                if accepted:
                    self.assertEqual(state['failed_delegations'], [])
                    self.assertEqual(state['outcome']['status'], 'completed')
                    self.assertEqual(state['resolved_delegations'][0]['session_id'], failure['session_id'])
                    self.assertEqual(state['resolved_delegations'][0]['resolved_by'], new)
                    self.assertEqual(state['resolved_delegations'][0]['revision'], revision)
                else:
                    self.assertEqual(len(state['failed_delegations']), 1)
                    self.assertNotEqual(state['outcome']['status'], 'completed')

    def test_completed_child_result_survives_parent_checkpoint(self):
        from unittest.mock import Mock
        done = {'sessionId': 'a'*16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Tests verified', 'outcome': {'status': 'completed',
                'evidence': ['test report'], 'remaining_work': [], 'errors': []}}
        delegate = Mock(return_value=json.dumps(done))
        _, state, _ = self.run_sequence([self.delegate_call(),
            self.result('partial', remaining=['verify another requirement'])], delegate=delegate)
        checkpoint = json.loads(json.dumps(state))
        resume = self.delegate_call()
        resume['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Return your previous result', 'session_id': 'a'*16})
        _, state, _ = self.run_sequence([resume, self.result('partial', remaining=['verify another requirement'])],
                                       delegate=delegate, state=checkpoint)
        delegate.assert_called_once()
        self.assertEqual(state['completed_delegations']['a'*16], done)
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_coordinator_can_check_the_result_after_whole_task_or_subtask(self):
        from unittest.mock import Mock
        done = {'sessionId': 'a'*16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Tests verified', 'outcome': {'status': 'completed',
                'evidence': ['test report'], 'remaining_work': [], 'errors': []}}
        for scope in ('whole_task', 'subtask'):
            with self.subTest(scope=scope):
                call = self.delegate_call()
                arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
                call['tool_calls'][0]['function']['arguments'] = json.dumps({**arguments, 'scope': scope})
                verify = {'tool_calls': [{'id': 'verify', 'function': {
                    'name': 'calculate', 'arguments': '{"expression":"35035+9250"}'}}]}
                delegate = Mock(return_value=json.dumps(done))
                with patch('popot_agents.tools.execute_tool', return_value='44285') as execute:
                    _, state, bodies = self.run_sequence([call, verify, self.result()], delegate=delegate)
                self.assertEqual(execute.call_count, 1)
                self.assertIn('tools', bodies[1])
                self.assertNotIn('scope', delegate.call_args.args[0])
                self.assertEqual(state['outcome']['status'], 'completed')

    def test_partial_whole_task_child_keeps_continuation_available(self):
        from unittest.mock import Mock
        call = self.delegate_call()
        arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
        call['tool_calls'][0]['function']['arguments'] = json.dumps({**arguments, 'scope': 'whole_task'})
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Tests remain', 'resumable': True,
            'outcome': {'status': 'partial', 'evidence': [], 'remaining_work': ['run tests'], 'errors': []}}))
        _, state, bodies = self.run_sequence([call, self.result('partial', remaining=['run tests'])],
                                             delegate=delegate)
        self.assertIn('tools', bodies[-1])
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_whole_task_requires_explicit_completed_outcome(self):
        from unittest.mock import Mock
        for outcome in (None, {'status': 'completed', 'evidence': [], 'errors': [], 'remaining_work': []}):
            with self.subTest(outcome=outcome):
                call = self.delegate_call()
                arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
                call['tool_calls'][0]['function']['arguments'] = json.dumps({**arguments, 'scope': 'whole_task'})
                delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
                    'state': 'TASK_STATE_COMPLETED', 'answer': 'Done', 'outcome': outcome}))
                _, _, bodies = self.run_sequence([call, self.result()], delegate=delegate)
                self.assertIn('tools', bodies[-1])

    def test_whole_task_final_format_repair_never_reopens_tools(self):
        from unittest.mock import Mock
        call = self.delegate_call()
        arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
        call['tool_calls'][0]['function']['arguments'] = json.dumps({**arguments, 'scope': 'whole_task'})
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Done', 'outcome': {'status': 'completed',
            'evidence': ['test report'], 'remaining_work': [], 'errors': []}}))
        _, state, bodies = self.run_sequence([call, {'content': 'Invalid JSON'},
            self.result('partial', remaining=['user requirement not covered by child'])], delegate=delegate)
        self.assertIn('tools', bodies[1])
        self.assertEqual(bodies[2].get('tool_choice'), 'none')
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        delegate.assert_called_once()

    def test_invalid_reuse_of_completed_child_does_not_end_parent_tools(self):
        from unittest.mock import Mock
        done = {'sessionId': 'a'*16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                'answer': 'Tests verified', 'outcome': {'status': 'completed',
                'evidence': ['test report'], 'remaining_work': [], 'errors': []}}
        invalid = self.delegate_call()
        invalid['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Different work', 'scope': 'whole_task',
            'session_id': 'a'*16, 'replaces_session_id': 'b'*16})
        _, _, bodies = self.run_sequence([self.delegate_call(), invalid, self.result()],
                                         delegate=Mock(return_value=json.dumps(done)))
        self.assertIn('tools', bodies[-1])
        self.assertIn('Replacement requires', bodies[-1]['messages'][-1]['content'])

    def test_mcp_cleanup_failure_preserves_the_received_result_without_repeating_write(self):
        calls = []
        class Client:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): raise RuntimeError('connection closed during cleanup')
            async def call_tool(self, name, arguments):
                calls.append(name)
                return SimpleNamespace(is_error=False, content=[SimpleNamespace(
                    type='text', text='Review submitted: review-123')])
        with patch('mcp.Client', Client), redirect_stderr(io.StringIO()):
            output = mcp_client.call_tool({}, 'submit_review', {})
        self.assertEqual(output, 'Review submitted: review-123')
        self.assertEqual(calls, ['submit_review'])

    def test_mcp_cleanup_timeout_preserves_success_and_error_receipts(self):
        for is_error in (False, True):
            with self.subTest(is_error=is_error):
                calls, closed = [], []
                class Client:
                    def __init__(self, *args): pass
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args):
                        try:
                            await asyncio.Event().wait()
                        finally:
                            closed.append(True)
                    async def call_tool(self, name, arguments):
                        calls.append(name)
                        return SimpleNamespace(is_error=is_error, content=[SimpleNamespace(
                            type='text', text='Review receipt: review-123')])
                with patch('mcp.Client', Client), redirect_stderr(io.StringIO()) as logs:
                    if is_error:
                        with self.assertRaises(mcp_client.MCPToolError) as caught:
                            mcp_client.call_tool({}, 'submit_review', {}, timeout_seconds=0.02)
                        self.assertIs(type(caught.exception), mcp_client.MCPToolError)
                        self.assertEqual(str(caught.exception), 'MCPToolError: Review receipt: review-123')
                    else:
                        output = mcp_client.call_tool({}, 'submit_review', {}, timeout_seconds=0.02)
                        self.assertEqual(output, 'Review receipt: review-123')
                self.assertEqual(calls, ['submit_review'])
                self.assertEqual(closed, [True])
                self.assertIn('mcp_cleanup_failed', logs.getvalue())

    def test_mcp_timeout_before_receipt_remains_unknown_and_cleans_up(self):
        closed = []
        class Client:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): closed.append(True)
            async def call_tool(self, name, arguments):
                await asyncio.Event().wait()
        with patch('mcp.Client', Client):
            with self.assertRaisesRegex(mcp_client.MCPTransportError, 'outcome is unknown'):
                mcp_client.call_tool({}, 'submit_review', {}, timeout_seconds=0.02)
        self.assertEqual(closed, [True])

    def test_transport_failure_returns_to_the_same_agent_for_readback(self):
        body_log, operations, state = [], [], {}
        names = ('publish', 'read_back')
        discovered = {'mcp__remote__'+name: {'server': 'remote', 'native_name': name,
            'schema': {'type': 'function', 'function': {'name': 'mcp__remote__'+name,
                       'parameters': {'type': 'object'}}}} for name in names}
        report = {'status': 'completed', 'answer': 'Publication verified: review-123',
                  'evidence': ['read_back: review-123 published'], 'remaining_work': [], 'errors': []}
        def response(req, **kwargs):
            body_log.append(json.loads(req.data))
            index = len(body_log)-1
            message = ({'tool_calls': [{'id': str(index), 'type': 'function', 'function': {
                'name': 'mcp__remote__'+names[index], 'arguments': '{}'}}]} if index < 2
                else {'content': json.dumps(report)})
            return io.BytesIO(json.dumps({'choices': [{'message': message}]}).encode())
        async def remote(config, name, arguments):
            operations.append(name)
            if name == 'publish': raise OSError('response disconnected after write')
            return 'review-123 published'
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
             patch.object(mcp_client, 'discover_tools', return_value=discovered), \
             patch.object(mcp_client, '_call_one', side_effect=remote), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
             redirect_stderr(io.StringIO()):
            answer = run_session('Publish and verify', {'mcpServers': {'remote': {}}}, state=state)
        self.assertEqual(answer, report['answer'])
        self.assertEqual(operations, ['publish', 'read_back'])
        error = json.loads(body_log[1]['messages'][-1]['content'])
        self.assertTrue(error['isError'])
        self.assertTrue(error['outcome_unknown'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_readback_that_evicts_an_earlier_push_receipt_still_reaches_the_model(self):
        from popot_agents.work_evidence import MAX_RECEIPTS
        sha, earlier_run, run = '1' * 40, 'a' * 32, 'b' * 32
        def receipt(index, **fields):
            return {'callId': f'call_{index}', 'observedAt': f'2026-12-16T21:{index:02d}:00+00:00',
                    'source': 'tool_result', 'tool': 'bash', 'runId': earlier_run, **fields}
        evidence = [receipt(0, kind='publication', status='observed', exitCode=0,
                            repository='acme/widgets', pullRequest=7, summary='pushed')]
        evidence += [receipt(index, kind='blocker', status='failed', summary='failed')
                     for index in range(1, MAX_RECEIPTS)]
        state = {'run_id': run, 'messages': [{'role': 'user', 'content': 'Fix it'}], 'tool_evidence': evidence,
                 'outcome': {'status': 'blocked', 'reason': 'publication_approval_required'}}
        name = 'mcp__github__pull_request_read'
        discovered = {name: {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}}
        def read(server, native, arguments, **kwargs):
            if arguments['method'] == 'get':
                return json.dumps({'number': 7, 'state': 'open', 'head': {'sha': sha}})
            return json.dumps({'check_runs': [{'name': 'CI', 'status': 'completed', 'conclusion': 'success'}]})
        with patch.object(mcp_client, 'discover_tools', return_value=discovered), \
                patch.object(mcp_client, 'call_tool', side_effect=read) as reads:
            _, saved, bodies = self.run_sequence(
                [self.result('partial', remaining=['Publish the fix'])], state=state,
                role={'tools': ['calculate'], 'mcpServers': {'github': {}}},
                run_context={'run_id': run, 'authorization': ['https://github.com/acme/widgets/pull/7 fix it']})
        self.assertEqual([call.args[2]['method'] for call in reads.call_args_list][:2], ['get', 'get_check_runs'])
        self.assertEqual(len(bodies), 1)
        self.assertNotIn('publication', [item['kind'] for item in saved['tool_evidence']])
        self.assertEqual(saved['published_pr'], {'repository': 'acme/widgets', 'pullRequest': 7})

    def test_last_round_can_report_verified_completion_but_not_unverified_completion(self):
        for evidence, expected in ((['result=4'], 'completed'), ([], 'partial')):
            with self.subTest(evidence=evidence):
                bodies, state = [], {}
                def response(req, **kwargs):
                    bodies.append(json.loads(req.data))
                    msg = ({'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {
                        'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}],
                        'reasoning_content': 'Long provider reasoning, not final evidence'} if len(bodies) == 1
                        else {'content': json.dumps({'status': 'completed', 'answer': '4',
                            'evidence': evidence, 'remaining_work': [], 'errors': []})})
                    return io.BytesIO(json.dumps({'choices': [{'message': msg}]}).encode())
                with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
                     redirect_stderr(io.StringIO()):
                    run_session('Calculate 2+2', {'tools': ['calculate'], 'max_tool_rounds': 1}, state=state)
                self.assertEqual(state['outcome']['status'], expected)
                self.assertNotIn('Long provider reasoning', bodies[-1]['messages'][-1]['content'])
                self.assertEqual(bodies[-1]['tool_choice'], 'none')

    def test_short_work_budget_goes_straight_to_final_instead_of_subsecond_request(self):
        clock, bodies, state = [0], [], {}
        def response(req, **kwargs):
            bodies.append(json.loads(req.data))
            clock[0] = 38.9  # 60s turn, 20s reserve; 1.1s of work would remain.
            message = ({'tool_calls': [{'id': 'c', 'function': {
                'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}]} if len(bodies) == 1
                else {'content': json.dumps({'status': 'completed', 'answer': '4',
                    'evidence': ['4'], 'remaining_work': [], 'errors': []})})
            return io.BytesIO(json.dumps({'choices': [{'message': message}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake',
                                    'HARNESS_TURN_TIMEOUT_SECONDS': '60'}, clear=True), \
             patch.dict(RUNTIME['model'], final_answer_reserve_seconds=20, final_answer_reserve_divisor=3), \
             patch.dict(RUNTIME['timeouts'], min_turn_seconds=2), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: clock[0]), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
             redirect_stderr(io.StringIO()):
            run_session('Calculate', {'tools': ['calculate']}, state=state)
        self.assertEqual(bodies[1].get('tool_choice'), 'none')
        self.assertEqual(len(bodies), 2)

    def test_explicit_replacement_carries_prior_decisions_and_resolves_only_its_failure(self):
        from unittest.mock import Mock
        from ax_local.worker.delegation import make_tools
        old, new = 'a'*16, 'b'*16
        for resumable in (False, True):
            with self.subTest(resumable=resumable):
                state, bodies = {}, []
                tools = make_tools({'AX_DELEGATION_URL': 'http://fake', 'AX_DELEGATION_TOKEN': 'test',
                                    'AX_DELEGATION_ROLES': '["code_reviewer"]'})
                failed = {'sessionId': old, 'role': 'code_reviewer', 'state': 'TASK_STATE_FAILED',
                          'isError': True, 'error': 'response lost', 'resumable': resumable,
                          'answer': 'Rejected G: hypothetical; review 123 may be published.',
                          'outcome': {'status': 'partial', 'evidence': ['G: hypothetical'],
                                      'remaining_work': ['verify review 123'], 'errors': []}}
                done = {'sessionId': new, 'role': 'code_reviewer', 'state': 'TASK_STATE_COMPLETED',
                        'answer': 'Review 123 verified. G remains rejected.', 'outcome': {
                        'status': 'completed', 'evidence': ['review 123 verified'], 'remaining_work': [], 'errors': []}}
                delegate = Mock(side_effect=[json.dumps(failed), json.dumps(done)])
                tools['delegate_task']['call'] = delegate
                arguments = [{'role': 'code_reviewer', 'task': 'Review PR'},
                             {'role': 'code_reviewer', 'task': 'Verify existing review', 'replaces_session_id': old}]
                report = {'status': 'partial' if resumable else 'completed', 'answer': 'Review verified',
                          'evidence': ['review 123 verified'], 'remaining_work': [], 'errors': []}
                def response(req, **kwargs):
                    bodies.append(json.loads(req.data))
                    index = len(bodies)-1
                    msg = ({'tool_calls': [{'id': str(index), 'function': {'name': 'delegate_task',
                           'arguments': json.dumps(arguments[index])}}]} if index < 2
                           else {'content': json.dumps(report)})
                    return io.BytesIO(json.dumps({'choices': [{'message': msg}]}).encode())
                with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=response), \
                     redirect_stderr(io.StringIO()):
                    run_session('Review PR', {'name': 'backend_engineer', 'max_tool_rounds': 2},
                             extra_tools=tools, state=state)
                self.assertEqual(delegate.call_count, 1 if resumable else 2)
                if not resumable:
                    sent = delegate.call_args.args[0]
                    self.assertNotIn('replaces_session_id', sent)
                    self.assertIn('Rejected G: hypothetical', sent['task'])
                    self.assertEqual(state['failed_delegations'], [])
                    self.assertEqual(state['outcome']['status'], 'completed')
                else:
                    self.assertEqual(state['outcome']['status'], 'partial')
