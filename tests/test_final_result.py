"""Final-answer recovery must never repeat tools or lose their receipts."""
import json
import unittest
from unittest.mock import Mock, patch

from tests import test_agent_reliability as helpers


class FinalResultTests(unittest.TestCase):
    run_sequence = helpers.AgentReliabilityTests.run_sequence
    result = staticmethod(helpers.AgentReliabilityTests.result)
    delegate_call = staticmethod(helpers.AgentReliabilityTests.delegate_call)

    def test_sophea_effort_depends_on_role_and_final_request(self):
        for host, model in [('platform.sophea.ai', 'qwen4-max:free'), ('omniroute', 'ax-free')]:
            env = {'HARNESS_UPSTREAM_HOST': host, 'HARNESS_MODEL': model,
                   'HARNESS_MODEL_PARAMETERS_JSON': '{"reasoning_effort":"high","max_tokens":8192}'}
            for role, effort in [('planner', 'low'), ('backend_engineer', 'high')]:
                with self.subTest(model=model, role=role):
                    _, _, bodies = self.run_sequence([{'content': 'bad JSON'}, self.result()],
                        role={'tools': ['calculate'], '_ax_role': role}, env=env)
                    self.assertEqual([b['reasoning_effort'] for b in bodies], [effort, 'low'])

    def test_unfinished_qa_retains_the_observed_suite_without_approving_the_task(self):
        sid = 'a' * 16
        check = {'source': 'tool_result', 'kind': 'checks', 'status': 'passed', 'tool': 'run_checks',
                 'revision': 'b' * 40, 'callId': 'qa-suite', 'sourceSessionId': sid, 'exitCode': 0,
                 'workingTreeClean': True, 'summary': '1641 passed, 32 skipped', 'skipCount': 32,
                 'outputArtifact': '.tool-results/' + 'c' * 32 + '.txt'}
        child = {'session_id': sid, 'role': 'qa_engineer', 'status': 'blocked', 'pending': False,
                 'error': 'report truncated', 'outcome': {'status': 'blocked', 'remaining_work': ['Check coverage']},
                 'observations': [check]}
        state = {'messages': [{'role': 'user', 'content': 'QA was pending'}],
                 'outcome': {'status': 'partial'}, 'failed_delegations': [[['qa_engineer', 'QA'], child]]}
        _, state, bodies = self.run_sequence([self.result('partial', remaining=['Check coverage'])], state=state)
        model_context = json.dumps(bodies[0]['messages'])
        self.assertIn('1641 passed, 32 skipped', model_context)
        self.assertNotIn(check['outputArtifact'], model_context)
        self.assertIn(check, state['outcome']['checks'])
        self.assertNotEqual(state['outcome']['status'], 'completed')

    def test_truncated_final_keeps_checks_without_retrying_an_empty_report(self):
        call = {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                               'arguments': '{"expression":"2+2"}'}}]}
        answer, state, bodies = self.run_sequence([call, ({'content': ''}, 'length'), self.result()],
            role={'tools': ['calculate'], 'max_tool_rounds': 1})
        self.assertEqual(len(bodies), 2)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('calculate', answer)
        self.assertIn('truncated_result', ' '.join(state['outcome']['errors']))

    def test_truncated_nonempty_final_can_be_replaced_by_a_short_report(self):
        call = {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                               'arguments': '{"expression":"2+2"}'}}]}
        answer, state, bodies = self.run_sequence(
            [call, ({'content': '{"status":"completed","answer":"unfinished'}, 'length'), self.result()],
            role={'tools': ['calculate'], 'max_tool_rounds': 1})
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertIn('truncated_result', bodies[-1]['messages'][0]['content'])
        self.assertIn('Return a shorter JSON object', bodies[-1]['messages'][0]['content'])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(answer, 'Result verified')

    def test_resumed_sophea_request_excludes_previous_turn_reasoning(self):
        prior = {'role': 'assistant', 'content': 'Inspect file', 'reasoning_content': 'r' * 32000,
                 'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate', 'arguments': '{}'}}]}
        state = {'messages': [prior, {'role': 'tool', 'tool_call_id': 'calc', 'content': '4'}],
                 'outcome': {'status': 'partial'}}
        _, _, bodies = self.run_sequence([self.result()], state=state, env={
            'HARNESS_UPSTREAM_HOST': 'platform.sophea.ai', 'HARNESS_MODEL': 'qwen4-max:free'})
        self.assertNotIn('reasoning_content', bodies[0]['messages'][0])
        self.assertIn('tool_calls', bodies[0]['messages'][0])
        self.assertEqual(bodies[0]['messages'][1]['content'], '4')

    def test_sophea_preserves_reasoning_for_the_active_tool_exchange(self):
        call = {'reasoning_content': 'current tool step', 'tool_calls': [{'id': 'calc', 'function': {
            'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}]}
        _, _, bodies = self.run_sequence([call, self.result()], env={
            'HARNESS_UPSTREAM_HOST': 'platform.sophea.ai', 'HARNESS_MODEL': 'qwen4-max:free'})
        self.assertIn({**call, 'role': 'assistant'}, bodies[-1]['messages'])

    def test_single_text_evidence_keeps_partial_report_without_another_request(self):
        message = self.result('partial', answer='Review finished. CI remains unverified.',
                              remaining=['Check CI'])
        report = json.loads(message['content'])
        report.update(evidence=' Read the PR metadata. ', revision='a' * 40,
                      verification_status='failed', findings=[{
                          'description': 'CI remains unverified', 'scope': 'in_scope', 'status': 'open'}])
        _, state, bodies = self.run_sequence([{'content': json.dumps(report)}, self.result()])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['evidence'], ['Read the PR metadata.'])
        self.assertEqual(state['outcome']['remaining_work'], report['remaining_work'])
        self.assertEqual(state['outcome']['verification_status'], 'failed')
        self.assertEqual(state['outcome']['findings'], report['findings'])

    def test_malformed_evidence_reports_the_item_without_echoing_its_contents(self):
        from popot_agents.worker.final_result import parse_result
        report = json.loads(self.result()['content'])
        report['evidence'] = ['check output', {'message': 'untrusted model data'}]
        with self.assertRaisesRegex(ValueError, r'invalid_evidence.*evidence\[1\]') as exc:
            parse_result(json.dumps(report))
        self.assertNotIn('untrusted model data', str(exc.exception))

    def test_repair_names_all_omitted_report_lists_in_one_attempt(self):
        from popot_agents.worker.final_result import parse_result
        incomplete = {'status': 'partial', 'revision': 'd' * 40, 'answer': 'CI is still failing'}
        with self.assertRaisesRegex(ValueError, 'missing required fields: evidence, remaining_work, errors'):
            parse_result(json.dumps(incomplete))

    def test_final_repair_uses_runtime_evidence_for_a_partial_report(self):
        report = json.loads(self.result('partial', remaining=['Recheck CI'])['content'])
        report['evidence'] = [{'status': 'passed', 'claimed': 'unverified model JSON'}]
        _, state, bodies = self.run_sequence([
            {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                'arguments': '{"expression":"2+2"}'}}]},
            {'content': 'not JSON'},
            {'content': json.dumps(report)},
        ])
        self.assertEqual(len(bodies), 3)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('Recheck CI', state['outcome']['remaining_work'])
        self.assertIn('Tool receipt calculate', '\n'.join(state['outcome']['evidence']))
        self.assertNotIn('unverified model JSON', json.dumps(state['outcome']))

    def test_format_repair_constrains_required_fields_without_changing_work_requests(self):
        _, state, bodies = self.run_sequence([{'content': 'not JSON'}, self.result()])
        self.assertNotIn('response_format', bodies[0])
        response_format = bodies[1]['response_format']
        self.assertEqual(response_format['type'], 'json_schema')
        self.assertTrue(response_format['json_schema']['strict'])
        schema = response_format['json_schema']['schema']
        self.assertEqual(set(schema['required']), {'status', 'answer', 'evidence', 'remaining_work', 'errors'})
        self.assertEqual(set(schema['properties']['status']['enum']), {'completed', 'partial', 'blocked', 'failed'})
        self.assertEqual(schema['properties']['answer'], {'type': 'string'})
        for key in ('evidence', 'remaining_work', 'errors'):
            self.assertEqual(schema['properties'][key], {'type': 'array', 'items': {'type': 'string'}})
        self.assertTrue(schema['additionalProperties'])  # Preserve revision and review/QA metadata.
        self.assertNotIn('tools', bodies[1])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_invalid_working_reply_can_reconcile_a_resumable_child(self):
        child_id = 'a' * 16
        blocked = {'sessionId': child_id, 'role': 'qa_engineer', 'resumable': True,
                   'state': 'TASK_STATE_COMPLETED', 'answer': 'CI results were unavailable', 'outcome': {
                       'status': 'blocked', 'reason': 'workflow_no_progress',
                       'remaining_work': ['Verify failed CI checks on the current revision']}}
        completed = {'sessionId': child_id, 'role': 'qa_engineer',
                     'state': 'TASK_STATE_COMPLETED', 'answer': 'CI checks verified', 'outcome': {
                         'status': 'completed', 'evidence': ['Verified checks on the current revision']}}
        resume = {'tool_calls': [{'id': 'continue-qa', 'function': {'name': 'delegate_task',
            'arguments': json.dumps({'role': 'qa_engineer', 'session_id': child_id,
                                     'task': 'Read the previously unavailable CI results'})}}]}
        delegate = Mock(side_effect=[json.dumps(blocked), json.dumps(completed)])
        _, state, bodies = self.run_sequence(
            [self.delegate_call(), {'content': 'not JSON'}, resume, self.result()], delegate=delegate)

        self.assertIn('delegate_task', {item['function']['name'] for item in bodies[2]['tools']})
        self.assertIn(child_id, bodies[2]['messages'][-1]['content'])
        self.assertNotIn('response_format', bodies[2])
        self.assertEqual(delegate.call_count, 2)
        self.assertEqual(delegate.call_args.args[0]['session_id'], child_id)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_invalid_working_reply_cannot_reopen_tools_after_round_budget(self):
        child_id = 'a' * 16
        delegate = Mock(return_value=json.dumps({
            'sessionId': child_id, 'role': 'qa_engineer', 'resumable': True,
            'state': 'TASK_STATE_COMPLETED', 'answer': 'CI results were unavailable', 'outcome': {
                'status': 'blocked', 'reason': 'workflow_no_progress',
                'remaining_work': ['Verify failed CI checks on the current revision']}}))
        _, state, bodies = self.run_sequence(
            [self.delegate_call(), {'content': 'not JSON'},
             self.result('partial', remaining=['Verify CI'])], delegate=delegate,
            role={'tools': ['calculate'], 'max_tool_rounds': 2})

        self.assertIn('tools', bodies[1])
        self.assertNotIn('tools', bodies[2])
        self.assertEqual(bodies[2]['response_format']['type'], 'json_schema')
        delegate.assert_called_once()
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_final_report_requests_json_before_any_format_error(self):
        call = {'tool_calls': [{'id': 'calculate', 'function': {'name': 'calculate',
                               'arguments': '{"expression":"2+2"}'}}]}
        _, state, bodies = self.run_sequence([call, self.result()],
            role={'tools': ['calculate'], 'max_tool_rounds': 1})
        self.assertNotIn('response_format', bodies[0])
        self.assertEqual(bodies[1]['response_format'], {'type': 'json_object'})
        self.assertEqual(bodies[1]['tool_choice'], 'none')
        self.assertNotIn('tools', bodies[1])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_blocked_child_final_preserves_receipts_when_format_repair_would_exceed_budget(self):
        clock = [0]
        child_id = 'a' * 16
        def blocked_child(*_args, **_kwargs):
            clock[0] = 847
            return json.dumps({'sessionId': child_id, 'role': 'qa_engineer',
                'state': 'TASK_STATE_COMPLETED', 'answer': 'CI failed.', 'outcome': {'status': 'blocked',
                'evidence': ['CI job failed'], 'remaining_work': ['Fix the failing CI job']}})
        def incomplete_report():
            clock[0] += 31
            return {'content': json.dumps({'status': 'partial', 'revision': 'd' * 40,
                                           'answer': 'Unverified conclusions about CI'})}
        delegate = Mock(side_effect=blocked_child)
        answer, state, bodies = self.run_sequence(
            [self.delegate_call(), incomplete_report, self.result()], delegate=delegate, clock=clock)
        self.assertEqual(len(bodies), 2)
        self.assertIn('evidence', bodies[1]['response_format']['json_schema']['schema']['required'])
        self.assertNotIn('tools', bodies[1])
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertIn('CI job failed', state['outcome']['evidence'])
        self.assertIn('Fix the failing CI job', state['outcome']['remaining_work'])
        self.assertNotIn('Unverified conclusions', answer)
        delegate.assert_called_once()

    def test_blocked_child_format_repair_reuses_negotiated_json_mode(self):
        from urllib.error import HTTPError
        def unsupported():
            raise HTTPError('http://fake/v1/chat/completions', 422, 'unsupported schema', {}, None)
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Tests failed.',
            'outcome': {'status': 'blocked', 'evidence': ['CI job failed']}}))
        _, state, bodies = self.run_sequence([self.delegate_call(), unsupported,
            {'content': 'not JSON'}, self.result('partial', remaining=['Fix CI'])],
            role={'tools': ['calculate'], 'max_tool_rounds': 1}, delegate=delegate)
        self.assertEqual([body['response_format']['type'] for body in bodies[1:]],
                         ['json_schema', 'json_object', 'json_object'])
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertIn('Fix CI', state['outcome']['remaining_work'])
        delegate.assert_called_once()

    def test_unsupported_schema_downgrades_only_final_generation(self):
        from urllib.error import HTTPError
        import io
        for status in (400, 422):
            with self.subTest(status=status):
                def unsupported():
                    raise HTTPError('http://fake/v1/chat/completions', status,
                                    'unsupported response_format', {}, io.BytesIO(b''))
                with patch('popot_agents.tools.execute_tool') as execute:
                    _, state, bodies = self.run_sequence([{'content': 'not JSON'}, unsupported, self.result()])
                self.assertEqual(len(bodies), 3)
                self.assertEqual(bodies[1]['response_format']['type'], 'json_schema')
                self.assertEqual(bodies[2]['response_format'], {'type': 'json_object'})
                self.assertTrue(all(b['tool_choice'] == 'none' and 'tools' not in b for b in bodies[1:]))
                self.assertEqual(state['outcome']['status'], 'completed')
                execute.assert_not_called()

    def test_both_unsupported_formats_have_one_bounded_final_only_fallback(self):
        from urllib.error import HTTPError
        import io
        def unsupported():
            raise HTTPError('http://fake/v1/chat/completions', 400,
                            'unsupported response_format', {}, io.BytesIO(b''))
        with patch('popot_agents.tools.execute_tool') as execute:
            _, state, bodies = self.run_sequence([{'content': 'not JSON'}, unsupported, unsupported, self.result()])
        self.assertEqual(len(bodies), 4)
        self.assertNotIn('response_format', bodies[-1])
        self.assertTrue(all(b['tool_choice'] == 'none' and 'tools' not in b for b in bodies[1:]))
        self.assertEqual(state['outcome']['status'], 'completed')
        execute.assert_not_called()

    def test_schema_does_not_accept_a_tool_shaped_report_or_repeat_tools(self):
        with patch('popot_agents.tools.execute_tool') as execute:
            _, state, bodies = self.run_sequence([{'content': 'not JSON'},
                {'content': '{"command":"git status"}'}])
        self.assertEqual(bodies[-1]['response_format']['type'], 'json_schema')
        self.assertEqual(state['outcome']['reason'], 'invalid_final_result')
        self.assertIn('invalid_status', str(state['outcome']['errors']))
        execute.assert_not_called()

    def test_format_compatibility_does_not_retry_authentication_errors(self):
        from urllib.error import HTTPError
        import io
        for status in (401, 403):
            with self.subTest(status=status):
                def denied():
                    raise HTTPError('http://fake/v1/chat/completions', status,
                                    'denied', {}, io.BytesIO(b''))
                with self.assertRaisesRegex(RuntimeError, f'HTTP {status}'):
                    self.run_sequence([{'content': 'not JSON'}, denied])

    def test_format_compatibility_cannot_extend_the_turn_deadline(self):
        from urllib.error import HTTPError
        import io
        clock = [0]
        def unsupported_at_deadline():
            clock[0] = 900
            raise HTTPError('http://fake/v1/chat/completions', 422,
                            'unsupported', {}, io.BytesIO(b''))
        _, state, bodies = self.run_sequence([{'content': 'not JSON'}, unsupported_at_deadline], clock=clock)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(state['outcome']['status'], 'partial')

    def test_invalid_final_checkpoint_repairs_format_without_repeating_work(self):
        _, state, _ = self.run_sequence([{'content': 'not JSON'}, {'content': 'still not JSON'}])
        self.assertEqual(state['outcome']['reason'], 'invalid_final_result')
        with patch('popot_agents.tools.execute_tool', return_value='4') as execute:
            _, resumed, bodies = self.run_sequence([
                {'tool_calls': [{'id': 'repeat-tests', 'function': {
                    'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}]}, self.result()], state=state)
        execute.assert_not_called()
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['tool_choice'], 'none')
        self.assertNotIn('tools', bodies[0])
        self.assertEqual(resumed['outcome']['reason'], 'invalid_final_result')

    def test_format_only_resume_does_not_depend_on_mcp_discovery(self):
        _, state, _ = self.run_sequence([{'content': 'not JSON'}, {'content': 'still not JSON'}])
        with patch('popot_agents.worker.mcp_client.discover_tools',
                   side_effect=RuntimeError('MCP is temporarily unavailable')) as discover:
            _, state, bodies = self.run_sequence([self.result('partial', remaining=['Verify CI'])],
                state=state, role={'tools': ['calculate'], 'mcpServers': {'github': {}}})
        discover.assert_not_called()
        self.assertEqual(bodies[0]['tool_choice'], 'none')
        self.assertEqual(state['outcome']['reason'], 'agent_reported')

    def test_valid_partial_format_repair_releases_the_next_turn_for_missing_work(self):
        _, state, _ = self.run_sequence([{'content': 'not JSON'}, {'content': 'still not JSON'}])
        _, state, bodies = self.run_sequence([self.result('partial', remaining=['Read the quality gate'])], state=state)
        self.assertEqual(bodies[0]['tool_choice'], 'none')
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        self.assertEqual(state['outcome']['remaining_work'], ['Read the quality gate'])
        _, _, bodies = self.run_sequence([self.result()], state=state)
        self.assertIn('tools', bodies[0])

    def test_blocked_child_preserves_repaired_report_without_accepting_completion(self):
        revision = 'd' * 40
        finding = {'description': 'Current regression test added', 'scope': 'in_scope', 'status': 'resolved'}
        report = {**json.loads(self.result()['content']), 'answer': 'UNACCEPTED MERGE-READY CLAIM',
                  'revision': revision, 'evidence': ['Current head checks: ' + revision],
                  'findings': [finding]}
        state = {'messages': [{'role': 'user', 'content': 'Verify code scanning'}],
                 'outcome': {'status': 'partial'}, 'failed_delegations': [[
                     ['security_engineer', 'Inspect alerts'], {'role': 'security_engineer',
                     'session_id': 'a' * 16, 'status': 'blocked', 'resumable': True,
                     'pending': False, 'error': 'HTTP 403: security_events:read required',
                     'outcome': {'status': 'blocked', 'evidence': [], 'errors': [],
                                 'remaining_work': ['Obtain security_events:read']}}]]}
        answer, state, bodies = self.run_sequence([
            {'content': 'bad JSON'}, {'content': json.dumps(report)}], state=state)
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertIn(report['evidence'][0], state['outcome']['evidence'])
        self.assertEqual(state['outcome']['findings'], [finding])
        self.assertIn(revision, answer)
        self.assertIn('security_events:read', answer)
        self.assertLess(answer.index('security_events:read'), answer.index(revision))
        self.assertNotIn('UNACCEPTED MERGE-READY CLAIM', answer)
        self.assertNotIn('tools', bodies[-1])

    def test_fallback_receipts_prefer_target_revision_despite_checkpoint_key_order(self):
        from popot_agents.worker.final_result import retained_receipts
        from popot_agents.runtime_config import RUNTIME
        revision = 'd' * 40
        children = {'current': {'sessionId': 'a' * 16, 'role': 'backend_engineer',
                    'answer': 'Current revision report', 'outcome': {
                        'revision': revision, 'evidence': ['Current checks']}},
                    'old': {'sessionId': 'b' * 16, 'role': 'qa_engineer',
                    'answer': 'Historical revision report', 'outcome': {
                        'revision': 'c' * 40, 'evidence': ['Old checks']}}}
        for items in (children, dict(reversed(list(children.items())))):
            with self.subTest(order=list(items)), patch.dict(RUNTIME['limits'], tool_evidence_count=2):
                receipts = retained_receipts([], items, target_revision=revision)
                self.assertTrue(all(revision in item for item in receipts))
                self.assertFalse(any('Historical revision' in item for item in receipts))

    def test_blocked_fallback_keeps_full_receipts_out_of_the_user_summary(self):
        child = {'sessionId': 'b' * 16, 'role': 'qa_engineer',
                 'answer': 'Historical report ' + 'x' * 3500 + ' END_OF_DURABLE_REPORT',
                 'outcome': {'status': 'completed', 'evidence': ['Historical checks']}}
        state = {'messages': [{'role': 'user', 'content': 'Inspect alerts'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': {'b' * 16: child},
                 'failed_delegations': [[['security_engineer', 'Inspect alerts'], {
                     'role': 'security_engineer', 'session_id': 'a' * 16, 'status': 'blocked',
                     'resumable': False, 'pending': False, 'error': 'HTTP 403',
                     'outcome': {'remaining_work': ['Obtain security_events:read']}}]]}
        answer, state, _ = self.run_sequence([
            {'content': 'bad JSON'}, {'content': 'invalid again'}], state=state)
        self.assertEqual(state['outcome']['status'], 'blocked')
        self.assertLess(len(answer), 3000)
        self.assertNotIn('END_OF_DURABLE_REPORT', answer)
        self.assertIn('END_OF_DURABLE_REPORT', '\n'.join(state['outcome']['evidence']))

    def test_target_child_is_not_displaced_by_historical_check_observations(self):
        from popot_agents.runtime_config import RUNTIME
        from popot_agents.worker.final_result import retained_receipts
        revision = 'd' * 40
        children = {'current': {'sessionId': 'a' * 16, 'role': 'qa_engineer',
                    'answer': 'Current revision report', 'outcome': {'revision': revision}}}
        old = {'source': 'tool_result', 'kind': 'checks', 'tool': 'bash',
               'summary': 'Historical tests', 'status': 'passed', 'revision': 'c' * 40}
        with patch.dict(RUNTIME['limits'], tool_evidence_count=1):
            receipts = retained_receipts([], children, [old], target_revision=revision)
        self.assertIn(revision, receipts[0])

    def test_findings_error_identifies_the_invalid_field_without_echoing_its_value(self):
        from popot_agents.worker.final_result import parse_result
        valid = {'description': 'Observed limitation', 'scope': 'out_of_scope',
                 'status': 'open', 'rationale': 'Present before this change'}
        cases = [
            ({}, 'findings must be a list'),
            (['PRIVATE_VALUE'], 'findings[0] must be an object'),
            ([{**valid, 'description': None}], 'findings[0].description must be a nonempty string'),
            ([{**valid, 'scope': 'PRIVATE_VALUE'}], 'findings[0].scope must be in_scope or out_of_scope'),
            ([valid, {**valid, 'status': []}], 'findings[1].status must be open or resolved'),
            ([{**valid, 'rationale': ''}],
             'findings[0].rationale must be a nonempty string for out_of_scope'),
        ]
        for findings, detail in cases:
            with self.subTest(detail=detail):
                report = {**json.loads(self.result()['content']), 'findings': findings}
                with self.assertRaises(ValueError) as caught:
                    parse_result(json.dumps(report))
                self.assertEqual(str(caught.exception), 'invalid_findings: ' + detail)
                self.assertNotIn('PRIVATE_VALUE', str(caught.exception))

    def test_findings_repair_receives_field_guidance_and_preserves_valid_findings(self):
        finding = {'description': 'Existing limitation', 'scope': 'out_of_scope',
                   'status': 'open', 'rationale': 'Outside the assigned change'}
        valid = {**json.loads(self.result()['content']), 'findings': [finding]}
        invalid = {**valid, 'findings': [{**finding, 'scope': 'out-of-scope'}]}
        with patch('popot_agents.progress.trace_event') as trace:
            _, state, bodies = self.run_sequence([
                {'content': json.dumps(invalid)}, {'content': json.dumps(valid)}])
        self.assertEqual(len(bodies), 2)
        self.assertNotIn('tools', bodies[-1])
        self.assertIn('findings[0].scope must be in_scope or out_of_scope',
                      bodies[-1]['messages'][0]['content'])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['outcome']['findings'], [finding])
        failure = next(call.kwargs for call in trace.call_args_list
                       if call.args[0] == 'final_result_invalid')
        self.assertEqual(failure['reason'], 'invalid_findings')
        self.assertEqual(failure['detail'], 'findings[0].scope must be in_scope or out_of_scope')

    def test_repaired_format_does_not_mask_an_unresolved_child_failure(self):
        state = {'messages': [{'role': 'user', 'content': 'Verify the requested work'}],
                 'outcome': {'status': 'partial'}, 'failed_delegations': [[
                     ['qa_engineer', 'Verify the artifact'], {'role': 'qa_engineer', 'session_id': None,
                     'status': 'incomplete', 'resumable': False, 'pending': False,
                     'error': 'Submission failed', 'outcome': {}}]]}
        answer, state, bodies = self.run_sequence([{'content': 'bad JSON'}, self.result()], state=state)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertEqual(state['outcome']['reason'], 'delegated_task_incomplete')
        self.assertNotIn('invalid final result', answer)
        self.assertEqual(state['outcome']['errors'], ['Submission failed'])

    def test_final_evidence_separates_tool_results_from_model_claims(self):
        from popot_agents.worker.final_result import evidence_transcript
        messages = [
            {'role': 'user', 'content': 'Review this PR'},
            {'role': 'assistant', 'content': 'Invented after-publication read-back',
             'reasoning': 'private reasoning', 'tool_calls': [{'id': 'read', 'function': {
                 'name': 'mcp__github__pull_request_read', 'arguments': '{"method":"get"}'}}]},
            {'role': 'tool', 'tool_call_id': 'read', 'content': '{"head":"abc"}'},
            {'role': 'assistant', 'tool_calls': [{'id': 'cp', 'function': {
                'name': 'review_checkpoint', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'cp', 'content': 'Claimed all tests passed'},
        ]
        transcript = evidence_transcript(messages)
        self.assertNotIn('Invented after-publication', json.dumps(transcript))
        self.assertNotIn('private reasoning', json.dumps(transcript))
        self.assertEqual(transcript[2]['source'], 'tool_result')
        self.assertEqual(transcript[2]['tool'], 'mcp__github__pull_request_read')
        self.assertEqual(transcript[-1]['source'], 'model_reported_progress')

    def test_final_transcript_omits_large_tool_arguments_but_keeps_receipt(self):
        from popot_agents.worker.final_result import evidence_transcript
        messages = [
            {'role': 'assistant', 'tool_calls': [{'id': 'write', 'function': {
                'name': 'write_file', 'arguments': json.dumps({'content': 'large body ' * 2000})}}]},
            {'role': 'tool', 'tool_call_id': 'write', 'content': 'wrote test.py'},
        ]
        transcript = evidence_transcript(messages)
        self.assertLess(len(json.dumps(transcript)), 2000)
        self.assertEqual(transcript[1]['content'], 'wrote test.py')
        self.assertEqual(transcript[0]['tool_calls'][0]['function']['name'], 'write_file')

    def test_oversized_final_transcript_keeps_authority_and_ordered_receipts(self):
        from popot_agents.worker.final_result import evidence_transcript
        scope = {'role': 'user', 'content': 'Verify the exact SHA. Do not push.'}
        messages = [{'role': 'system', 'content': 'old history ' * 5000}, scope]
        for i in ('a', 'b'):
            messages.extend([
                {'role': 'assistant', 'tool_calls': [{'id': i, 'function': {'name': 'bash'}}]},
                {'role': 'tool', 'tool_call_id': i, 'content': i * 10000},
            ])
        transcript = evidence_transcript(messages, context=[scope], budget_chars=4000)
        text = json.dumps(transcript)
        self.assertLessEqual(len(text), 4000)
        self.assertIn(scope['content'], text)
        self.assertEqual([item['call_id'] for item in transcript if 'call_id' in item], ['a', 'b'])
        self.assertNotIn('old history', text)

    def test_format_repair_does_not_treat_invalid_answer_as_evidence(self):
        _, _, bodies = self.run_sequence([
            {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                'arguments': '{"expression":"2+2"}'}}]},
            {'content': 'Unverified claim: published 12 comments'}, self.result()])
        transcript = bodies[-1]['messages'][-1]['content']
        self.assertNotIn('Unverified claim', transcript)
        self.assertIn('tool_result', transcript)

    def test_final_evidence_preserves_order_and_historical_child_attribution(self):
        from popot_agents.worker.final_result import evidence_transcript
        messages = []
        for identifier, name, result in [
                ('memory', 'mcp__cognee__recall', 'old CI success'),
                ('before', 'mcp__github__pull_request_read', '12 threads'),
                ('write', 'mcp__github__pull_request_review_write', 'published'),
                ('head', 'mcp__github__pull_request_read', 'head abc'),
                ('child', 'delegate_task', 'child reported success')]:
            messages.extend([{'role': 'assistant', 'tool_calls': [{'id': identifier,
                'function': {'name': name, 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': identifier, 'content': result}])
        receipts = [item for item in evidence_transcript(messages) if 'call_id' in item]
        self.assertEqual([item['call_id'] for item in receipts],
                         ['memory', 'before', 'write', 'head', 'child'])
        self.assertEqual(receipts[0]['source'], 'historical_memory')
        self.assertEqual(receipts[-1]['source'], 'delegated_report')
        self.assertEqual(receipts[3]['content'], 'head abc')

    def test_original_assistant_context_is_kept_as_context_not_current_proof(self):
        from popot_agents.worker.final_result import evidence_transcript
        previous = {'role': 'assistant', 'content': 'Original draft to translate'}
        transcript = evidence_transcript([previous, {'role': 'user', 'content': 'Translate it'},
            {'role': 'assistant', 'content': 'Unsupported current claim'}], context=[previous])
        self.assertEqual(transcript[0]['source'], 'scope_or_context_not_execution_evidence')
        self.assertEqual(transcript[0]['content'], previous['content'])
        self.assertNotIn('Unsupported current claim', json.dumps(transcript))

    def test_fallback_receipts_do_not_treat_checkpoints_as_observed_results(self):
        from popot_agents.worker.final_result import retained_receipts
        receipts = retained_receipts([{'role': 'assistant', 'tool_calls': [{
            'id': 'checkpoint', 'function': {'name': 'review_checkpoint'}}]},
            {'role': 'tool', 'tool_call_id': 'checkpoint', 'content': 'Claimed CI passed'}], {})
        self.assertEqual(receipts, [])

    def test_failed_format_repair_preserves_completed_child_evidence(self):
        url = 'https://github.com/example/repo/pull/80#pullrequestreview-123'
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Published and read back: ' + url,
            'outcome': {'status': 'completed', 'evidence': [url], 'remaining_work': [], 'errors': []}}))
        answer, state, bodies = self.run_sequence([self.delegate_call(),
            {'content': 'Published: ' + url}, {'content': 'invalid again'}], delegate=delegate)
        delegate.assert_called_once()
        self.assertEqual(len(bodies), 3)
        self.assertNotIn('tools', bodies[-1])
        self.assertIn(url, answer)
        self.assertIn(url, '\n'.join(state['outcome']['evidence']))
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertTrue(any(m.get('content') == 'invalid again' for m in state['messages']))

    def test_empty_content_with_reasoning_gets_one_tool_free_repair(self):
        answer, state, bodies = self.run_sequence([
            {'content': '', 'reasoning': 'I should return a JSON result'}, self.result()])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(bodies), 2)
        self.assertNotIn('tools', bodies[-1])

    def test_format_repair_is_request_scoped_when_required_verification_remains(self):
        from popot_agents.prompts import render_prompt
        partial = self.result('partial', remaining=['Obtain independent QA at the target revision'])
        _, state, bodies = self.run_sequence([{'content': 'bad JSON'}, partial])
        repair_prefix = render_prompt('reporting/repair', reason='invalid_json', result_contract='').splitlines()[0]
        self.assertEqual(bodies[-1]['messages'][0]['content'].splitlines()[0], repair_prefix)
        self.assertNotIn('tools', bodies[-1])
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertFalse(any(m.get('role') == 'system' and repair_prefix in m.get('content', '')
                             for m in state['messages']))
        delegate = Mock(return_value=json.dumps({'sessionId': 'a'*16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'QA assessed', 'outcome': {
                'status': 'completed', 'evidence': ['QA check'], 'errors': [], 'remaining_work': []}}))
        _, resumed, requests = self.run_sequence([self.delegate_call(), self.result()], state=state, delegate=delegate)
        delegate.assert_called_once()
        self.assertIn('tools', requests[0])
        self.assertFalse(any(m.get('role') == 'system' and repair_prefix in m.get('content', '')
                             for m in requests[0]['messages']))
        self.assertEqual(resumed['outcome']['status'], 'completed')

    def test_legacy_checkpoint_drops_only_runtime_format_repair_directives(self):
        from popot_agents.prompts import render_prompt
        repair = render_prompt('reporting/repair', reason='invalid_json', result_contract='OLD CONTRACT')
        context = {'role': 'system', 'content': 'Keep independent QA and the original deadline'}
        quoted = {'role': 'user', 'content': repair}
        state = {'messages': [context, quoted, {'role': 'system', 'content': repair}],
                 'outcome': {'status': 'partial'}}
        _, _, bodies = self.run_sequence([self.result('partial', remaining=['QA'])], state=state)
        messages = bodies[0]['messages']
        self.assertIn(context, messages)
        self.assertIn(quoted, messages)
        self.assertFalse(any(m.get('role') == 'system' and m.get('content') == repair for m in messages),
                         'Legacy runtime repair directive must not govern a new work turn')

    def test_format_repair_does_not_bypass_missing_independent_verification(self):
        child = {'sessionId': 'a'*16, 'role': 'backend_engineer', 'outcome': {
            'status': 'completed', 'revision': 'b'*40, 'evidence': ['implementation observed'],
            'errors': [], 'remaining_work': []}}
        state = {'messages': [{'role': 'user', 'content': 'Verify the implementation'}],
                 'outcome': {'status': 'partial'}, 'completed_delegations': {'a'*16: child}}
        _, state, bodies = self.run_sequence([{'content': 'bad JSON'}, self.result()], state=state,
            role={'name': 'planner', '_workflow_coordinator': True, 'tools': []})
        self.assertEqual(state['outcome']['reason'], 'workflow_validation_missing')
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('code_reviewer, qa_engineer', ' '.join(state['outcome']['remaining_work']))
        self.assertNotIn('tools', bodies[-1])

    def test_invalid_forced_final_also_gets_one_format_repair(self):
        clock = [0]
        def first():
            clock[0] = 780
            return {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
                'arguments': '{"expression":"2+2"}'}}]}
        _, state, bodies = self.run_sequence([first, {'content': 'not JSON'}, self.result()], clock=clock)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertTrue(all(b.get('tool_choice') == 'none' for b in bodies[1:]))

    def test_invalid_results_keep_tool_receipts_without_claiming_completion(self):
        call = {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
            'arguments': '{"expression":"2+2"}'}}]}
        answer, state, _ = self.run_sequence([call, {'content': 'bad'}, {'content': 'bad again'}])
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('calculate', '\n'.join(state['outcome']['evidence']))
        self.assertIn('4', answer)

    def test_final_response_diagnostics_identify_schema_error_without_content(self):
        with patch('popot_agents.progress.trace_event') as trace:
            _, state, _ = self.run_sequence([{'content': '{}'}, {'content': 'bad'}])
        events = [c.kwargs for c in trace.call_args_list if c.args[0] == 'final_result_invalid']
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]['reason'], 'invalid_status')
        self.assertEqual(events[1]['reason'], 'invalid_json')
        self.assertNotIn('content', events[0])
        self.assertIn('invalid_json', state['outcome']['errors'][0])

    def test_fenced_json_is_parsed_without_another_request(self):
        result = self.result()['content']
        _, state, bodies = self.run_sequence([{'content': '```json\n' + result + '\n```'}])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(bodies), 1)

    def test_multiline_report_is_normalized_without_a_model_repair(self):
        answer = 'Проверено:\n| check | result |\n| tests | PASS |\r\n\tExit 0'
        report = self.result(answer=answer)['content']
        report = report.replace('\\n', '\n').replace('\\r', '\r').replace('\\t', '\t')
        with patch('popot_agents.progress.trace_event') as trace:
            actual, state, bodies = self.run_sequence([{'content': report}, self.result(answer=answer)])
        self.assertEqual(actual, answer)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(bodies), 1, 'Formatting alone must not spend another model request')
        self.assertFalse(any(c.args[0] == 'final_result_invalid' for c in trace.call_args_list))

    def test_trailing_separators_preserve_report_data_without_a_model_repair(self):
        from popot_agents.worker.final_result import parse_result
        report = {'status': 'partial', 'answer': 'Keep ,} and ,] and \\"quoted\\" text',
                  'evidence': ['stdout: ok'], 'remaining_work': ['QA'], 'errors': [],
                  'findings': [{'description': 'verify', 'scope': 'in_scope', 'status': 'open'}]}
        text = json.dumps(report, ensure_ascii=False).replace('"stdout: ok"]', '"stdout: ok",]')
        text = text.replace('"status": "open"}', '"status": "open",}').removesuffix('}') + ',}'
        self.assertEqual(parse_result(text), report)

    def test_transport_wrappers_accept_bom_and_crlf_without_extracting_prose(self):
        from popot_agents.worker.final_result import parse_result
        report = self.result()['content']
        for text in ('\ufeff' + report, '```json\r\n' + report + '\r\n```',
                     '```JSON \n' + report + '\n```'):
            with self.subTest(text=text[:12]):
                self.assertEqual(parse_result(text), json.loads(report))

    def test_normalization_does_not_guess_missing_data_or_accept_invalid_schema(self):
        from popot_agents.worker.final_result import parse_result
        valid = self.result()['content']
        for text in (valid[:-1], valid + valid, 'prefix ' + valid, valid + '\nDone',
                     valid.replace('Result verified', 'broken "quote'),
                     valid.replace('Result verified', 'bad\\q'),
                     valid.replace('Result verified', 'bad\x00control'),
                     valid.replace('"errors": []', '"errors": [,]'),
                     valid.replace('"errors": []', '"errors": [1,,]'),
                     valid.replace('"errors": []', '"errors": {,}'),
                     '{"status":"completed","answer":"text",}',
                     valid.replace('"errors": []', '"errors": "none"')):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_result(text)
        truncated = valid.replace('Result verified', 'line\nbreak')
        with self.assertRaisesRegex(ValueError, 'truncated_result'):
            parse_result(truncated, 'length')

    def test_cloud_format_repair_disables_thinking_without_changing_work_requests(self):
        parameters = {'reasoning': {'enabled': True}}
        _, _, bodies = self.run_sequence([{'content': 'bad'}, self.result()], env={
            'HARNESS_UPSTREAM_HOST': 'ollama.com',
            'HARNESS_MODEL_PARAMETERS_JSON': json.dumps(parameters)})
        self.assertEqual(bodies[0]['reasoning'], {'enabled': True})
        self.assertEqual(bodies[-1]['reasoning_effort'], 'none')
        self.assertNotIn('reasoning', bodies[-1])
        self.assertNotIn('response_format', bodies[-1])
        self.assertEqual(bodies[-1]['temperature'], 0)

    def test_format_repair_timeout_preserves_receipt_and_does_not_retry_work(self):
        def timeout():
            raise TimeoutError('provider timeout')
        call = {'tool_calls': [{'id': 'calc', 'function': {'name': 'calculate',
            'arguments': '{"expression":"2+2"}'}}]}
        from popot_agents.runtime_config import RUNTIME
        with patch.dict(RUNTIME['model'], {'request_retries': 0}):
            answer, state, bodies = self.run_sequence([call, {'content': 'bad'}, timeout])
        self.assertEqual(len(bodies), 3)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertIn('calculate', answer)

    def test_parser_rejects_truncation_even_when_content_is_valid_json(self):
        from popot_agents.worker.final_result import parse_result
        with self.assertRaisesRegex(ValueError, 'truncated_result'):
            parse_result(self.result()['content'], 'length')
        for content in ('[]', '{"status": "completed"}', 'prefix ' + self.result()['content']):
            with self.subTest(content=content), self.assertRaises(ValueError):
                parse_result(content)

    def test_retained_receipts_redact_credentials_and_keep_errors_as_receipts(self):
        from popot_agents.worker.final_result import retained_receipts
        with patch.dict('os.environ', {'GITHUB_PERSONAL_ACCESS_TOKEN': 'secret-test-value'}):
            receipts = retained_receipts([{'role': 'assistant', 'tool_calls': [
                {'id': 'write', 'function': {'name': 'mcp__github__write'}}]},
                {'role': 'tool', 'tool_call_id': 'write',
                 'content': '{"isError":true,"error":"secret-test-value"}'}], {})
        self.assertNotIn('secret-test-value', '\n'.join(receipts))
        self.assertIn('isError', receipts[0])
        self.assertIn('outcome requires interpretation', receipts[0])

    def test_retained_tool_receipt_is_short_and_links_full_output(self):
        from popot_agents.worker.final_result import retained_receipts
        artifact='.tool-results/'+'a'*32+'.txt'
        content='exit_code=0\n'+'long output\n'*300+f'Full output: {artifact}\n'
        receipts=retained_receipts([{'role':'assistant','tool_calls':[
            {'id':'shell','function':{'name':'bash'}}]},
            {'role':'tool','tool_call_id':'shell','content':content}],{})
        self.assertEqual(len(receipts),1)
        self.assertLess(len(receipts[0]),500)
        self.assertIn('exit_code=0',receipts[0])
        self.assertIn(artifact,receipts[0])

    def test_blank_child_and_tool_entries_are_skipped_and_own_tools_are_not_receipts(self):
        from popot_agents.worker.final_result import retained_receipts
        children = {'s': {'role': 'backend_engineer', 'sessionId': 'b'*16, 'answer': 'tests green',
                          'outcome': {'evidence': [None, '   ', 'exit code 0']}}}
        messages = [{'role': 'assistant', 'tool_calls': [
            {'id': 'checkpoint', 'function': {'name': 'review_checkpoint'}},
            {'id': 'read', 'function': {'name': 'read_file'}}]},
            {'role': 'tool', 'tool_call_id': 'checkpoint', 'content': 'claimed review passed'},
            {'role': 'tool', 'tool_call_id': 'read', 'content': '   '},
            {'role': 'tool', 'tool_call_id': 'lost', 'content': 'orphan stdout'}]
        receipts = retained_receipts(messages, children)
        joined = '\n'.join(receipts)
        self.assertIn('exit code 0', joined)
        self.assertIn('Tool receipt tool (lost)', joined)
        self.assertNotIn('claimed review passed', joined)
        self.assertEqual(len(receipts), 3)

    def test_child_receipts_preserve_order_deduplication_and_limit_after_redaction(self):
        from popot_agents.worker.final_result import retained_receipts
        from popot_agents.runtime_config import RUNTIME
        children = {
            'first': {'role': 'backend_engineer', 'sessionId': 'a'*16, 'answer': 'first secret-test-value',
                      'outcome': {'evidence': ['first secret-test-value', '', None, 'check passed']}},
            'second': {'role': 'qa_engineer', 'sessionId': 'b'*16, 'answer': 'second',
                       'outcome': {'evidence': ['must be truncated']}},
        }
        with patch.dict(RUNTIME['limits'], {'tool_evidence_count': 3, 'tool_evidence_chars': 100}), \
             patch.dict('os.environ', {'GITHUB_PERSONAL_ACCESS_TOKEN': 'secret-test-value'}):
            receipts = retained_receipts([], children)
        first = f"Child backend_engineer (sessionId={'a'*16}) reported: "
        second = f"Child qa_engineer (sessionId={'b'*16}) reported: "
        self.assertEqual(receipts, [first + 'first [REDACTED]', first + 'check passed', second + 'second'])


def test_remote_observation_receipt_keeps_child_attribution():
    from popot_agents.worker.final_result import _observation_receipt

    receipt = {'kind': 'ci', 'tool': 'mcp__github__pull_request_read',
               'sourceSessionId': 'child-1', 'status': 'passed'}
    assert 'child_session=child-1' in _observation_receipt(receipt, 400)


def test_bounded_evidence_transcript_stops_at_the_first_receipt_that_does_not_fit():
    from popot_agents.worker.final_result import evidence_transcript

    messages = [{'role': 'user', 'content': 'scope'},
                {'role': 'tool', 'tool_call_id': 'old', 'content': 'x' * 4000},
                {'role': 'tool', 'tool_call_id': 'new', 'content': 'small'}]
    bounded = evidence_transcript(messages, budget_chars=600)
    assert [item['call_id'] for item in bounded if 'call_id' in item] == ['new']
    assert bounded[0]['content'] == 'scope'


def test_bounded_transcript_skips_observations_that_do_not_fit():
    from popot_agents.worker.final_result import _bounded_transcript

    scope = [{'role': 'user', 'content': 'task'}]
    recorded = [{'source': 'recorded_tool_result', 'content': 'x' * 500}]
    result = _bounded_transcript([recorded[0]], scope, [], 10, recorded)
    assert result[0] == {**scope[0], 'source': 'scope_or_context_not_execution_evidence'}
    assert [entry['source'] for entry in result[1:]] == ['runtime_notice']
    assert recorded[0] not in result
