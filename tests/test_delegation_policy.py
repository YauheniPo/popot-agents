import io
import json
import os
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from popot_agents.worker.pi_session import run_session


PR = 'https://github.com/example/project/pull/70'


class DelegationRoutingTests(unittest.TestCase):
    def test_final_partial_preserves_parent_findings_alongside_unfinished_child(self):
        self.delegate.return_value = json.dumps({
            'sessionId': '0123456789abcdef', 'role': 'code_reviewer', 'state': 'TASK_STATE_COMPLETED',
            'answer': 'Diff inspected; tests remain.', 'resumable': True,
            'outcome': {'status': 'partial', 'evidence': ['diff read'],
                        'remaining_work': ['run tests'], 'errors': []}})
        report = {'status': 'partial', 'answer': 'Parent verified existing comments.',
                  'evidence': ['comments inspected'], 'remaining_work': ['publish'], 'errors': []}
        replies = [
            {'tool_calls': [{'id': 'review', 'function': {'name': 'delegate_task',
                'arguments': json.dumps({'role': 'code_reviewer', 'task': 'Review'})}}]},
            {'content': json.dumps(report)}]
        state = {}
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                   io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())), \
             redirect_stderr(io.StringIO()):
            answer = run_session('Review ' + PR, {**self.role, 'max_tool_rounds': 1},
                              extra_tools=self.tools, state=state)
        self.assertIn('Parent verified existing comments', answer)
        self.assertIn('Diff inspected', answer)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['evidence'], ['comments inspected', 'diff read'])
        self.assertEqual(state['outcome']['remaining_work'], ['publish', 'run tests'])
        self.delegate.assert_called_once()

    def test_final_fallback_keeps_child_blocker_and_evidence_after_failed_continuation(self):
        session = '0123456789abcdef'
        for resume_fails in (False, True):
            with self.subTest(resume_fails=resume_fails):
                blocked = {'sessionId': session, 'role': 'code_reviewer', 'state': 'TASK_STATE_COMPLETED',
                    'answer': 'Publication blocked by an existing pending review: ' + PR,
                    'resumable': True, 'isError': True, 'error': 'delegated task is incomplete',
                    'outcome': {'status': 'blocked', 'reason': 'existing_pending_review',
                        'evidence': ['Verified head at ' + PR], 'remaining_work': ['resolve existing draft'],
                        'errors': ['pending review']}}
                results = [json.dumps(blocked)]
                def call(identifier, args):
                    return {'tool_calls': [{'id': identifier, 'function': {
                        'name': 'delegate_task', 'arguments': json.dumps(args)}}]}
                replies = [call('start', {'role': 'code_reviewer', 'task': 'Review'})]
                if resume_fails:
                    results.append(json.dumps({'sessionId': session, 'role': 'code_reviewer',
                        'state': 'TASK_STATE_FAILED', 'isError': True, 'resumable': False,
                        'answer': '', 'error': 'worker request timed out', 'outcome': {'status': 'failed'}}))
                    replies.append(call('resume', {'role': 'code_reviewer', 'session_id': session,
                                                   'task': 'Finish verification'}))
                # Some providers ignore tool_choice=none. No final tool may run.
                replies.append(call('forbidden-final', {'role': 'code_reviewer', 'task': 'Start over'}))
                self.delegate.side_effect = results
                state, bodies = {}, []
                def respond(request, **kwargs):
                    bodies.append(json.loads(request.data))
                    return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
                with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
                     redirect_stderr(io.StringIO()):
                    answer = run_session('Review ' + PR, {**self.role, 'max_tool_rounds': len(results)},
                                      extra_tools=self.tools, state=state)
                self.assertIn('Publication blocked by an existing pending review', answer)
                self.assertIn(PR, answer)
                self.assertIn('Verified head at ' + PR, state['outcome']['evidence'])
                self.assertIn('resolve existing draft', state['outcome']['remaining_work'])
                self.assertEqual(len(state['failed_delegations']), 1)
                self.assertEqual(state['outcome']['status'], 'blocked')
                self.assertEqual(bodies[-1]['tool_choice'], 'none')

    def test_wrong_session_or_unresolved_work_cannot_satisfy_continuation(self):
        from popot_agents.worker.delegation_policy import completed_answer
        result = {'sessionId': '0123456789abcdef', 'role': 'code_reviewer',
                  'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified',
                  'outcome': {'status': 'completed', 'errors': [], 'remaining_work': []}}
        with self.assertRaises(RuntimeError):
            completed_answer(json.dumps(result), 'code_reviewer', session_id='1111111111111111')
        result['outcome']['errors'] = ['Unresolved write failure']
        with self.assertRaises(RuntimeError):
            completed_answer(json.dumps(result), 'code_reviewer', session_id=result['sessionId'])

    def test_parent_rejects_premature_answer_and_continues_partial_child_by_session(self):
        session = '0123456789abcdef'
        self.delegate.side_effect = [json.dumps({
            'sessionId': session, 'role': 'code_reviewer', 'state': 'TASK_STATE_COMPLETED',
            'answer': 'Read the diff; tests remain', 'resumable': True,
            'outcome': {'status': 'partial', 'reason': 'work_budget_exhausted'}}),
            json.dumps({'sessionId': session, 'role': 'code_reviewer', 'state': 'TASK_STATE_COMPLETED',
                        'answer': 'Tests verified; review complete', 'outcome': {'status': 'completed',
                            'evidence': ['Tests verified against the existing diff'], 'remaining_work': [], 'errors': []}})]
        def call(identifier, args):
            return {'tool_calls': [{'id': identifier, 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps(args)}}]}
        replies = [call('start', {'role': 'code_reviewer', 'task': 'Review'}),
                   {'content': json.dumps({'status': 'completed', 'answer': 'Everything succeeded',
                                           'evidence': [], 'remaining_work': [], 'errors': []})},
                   call('wrong-restart', {'role': 'code_reviewer', 'task': 'Run remaining checks'}),
                   call('resume', {'role': 'code_reviewer', 'session_id': session,
                                   'task': 'Run the remaining checks against the existing diff'}),
                   {'content': json.dumps({'status': 'completed', 'answer': 'Tests and review verified',
                                           'evidence': ['Child verified tests and review'],
                                           'remaining_work': [], 'errors': []})}]
        requests, state = [], {}
        def reply(request, **kwargs):
            requests.append(json.loads(request.data))
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            answer = run_session('Review this PR; do not publish ' + PR, self.role,
                              extra_tools=self.tools, state=state)
        self.assertEqual(answer, 'Tests and review verified')
        self.assertEqual(self.delegate.call_count, 2)
        resumed = self.delegate.call_args.args[0]
        self.assertEqual(resumed['role'], 'code_reviewer')
        self.assertEqual(resumed['session_id'], session)
        self.assertIn('do not publish', resumed['task'])
        self.assertIn('proposed answer is incomplete', requests[2]['messages'][-1]['content'])
        self.assertIn('session_id=', requests[3]['messages'][-1]['content'])
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['failed_delegations'], [])

    def test_harness2_runs_before_model_selected_delegation(self):
        role = {**self.role, 'harness2': {'enabled': True, 'mode': 'execution'}}
        with patch('popot_agents.worker.harness2.refine_role', return_value=role) as refine:
            self.run_task('Review PR ' + PR, role=role, specialist='code_reviewer')
        refine.assert_called_once()
        self.delegate.assert_called_once()

    def setUp(self):
        self.enterContext(patch('popot_agents.worker.pi_session.model_contract',
                                return_value={'pr_requirements': None, 'artifact_requirements': {}}))
        self.delegate = Mock(return_value=json.dumps({
            'sessionId': '0123456789abcdef', 'role': 'code_reviewer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Verified current head; no findings.',
            'truncated': False}))
        self.tools = {'delegate_task': {'schema': {'type': 'function', 'function': {
            'name': 'delegate_task', 'description': 'Available specialists.',
            'parameters': {'type': 'object', 'properties': {
                'role': {'type': 'string', 'enum': ['qa_engineer', 'code_reviewer']}}}}},
            'call': self.delegate}}
        self.role = {'name': 'backend_engineer', 'tools': ['bash'],
                     'allowed_roles': ['qa_engineer', 'code_reviewer']}

    def run_task(self, task, role=None, extra_tools=None, specialist=None):
        self.requests = []
        replies = []
        if specialist:
            replies.append({'tool_calls': [{'id': 'delegate', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({'role': specialist, 'task': 'Check the task'})}}]})
        replies.append({'content': 'Suggested comments'})
        def reply(call, **_kwargs):
            self.requests.append(json.loads(call.data))
            return io.BytesIO(json.dumps({'choices': [{'message': {'role': 'assistant', **replies.pop(0)}}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply) as model, \
             patch('popot_agents.tools.execute_tool') as local, \
             redirect_stderr(io.StringIO()):
            answer = run_session(task, role or self.role,
                              extra_tools=self.tools if extra_tools is None else extra_tools)
        return answer, model, local

    def test_pr_review_uses_model_selected_reviewer_and_preserves_user_request(self):
        answer, model, local = self.run_task('проверь этот PR и сделай code review ' + PR,
                                           specialist='code_reviewer')
        self.delegate.assert_called_once()
        handoff = self.delegate.call_args.args[0]
        self.assertEqual(handoff['role'], 'code_reviewer')
        self.assertIn(PR, handoff['task'])
        self.assertIn('проверь этот PR', handoff['task'])
        self.assertEqual(answer, 'Suggested comments')
        self.assertEqual(model.call_count, 2)
        child = json.loads(self.requests[-1]['messages'][-1]['content'])
        self.assertIn('Verified current head', child['answer'])
        self.assertEqual(child['sessionId'], '0123456789abcdef')
        local.assert_not_called()

    def test_readonly_review_constraints_do_not_turn_review_into_implementation(self):
        self.run_task('Review this PR, do not change or edit code: ' + PR, specialist='code_reviewer')
        self.delegate.assert_called_once()

    def test_explicit_no_delegation_is_honored(self):
        self.run_task('Не используй delegate_task. Сделай code review ' + PR)
        self.delegate.assert_not_called()

    def test_user_language_does_not_trigger_delegation_before_the_model(self):
        for task in ('Review this PR ' + PR,
                     'Проверь этот PR ' + PR,
                     'Revisa los cambios de esta solicitud: ' + PR,
                     'この変更を確認してください: ' + PR,
                     'راجع التغييرات في هذا الطلب: ' + PR):
            with self.subTest(task=task):
                self.delegate.reset_mock()
                _answer, model, _local = self.run_task(task)
                model.assert_called_once()
                self.delegate.assert_not_called()
                self.assertIn({'role': 'user', 'content': task}, self.requests[0]['messages'])

    def test_comment_followup_carries_pr_and_explicit_user_constraints(self):
        history = [
            {'role': 'user', 'content': 'Сделай review ' + PR + '. Не меняй код и не мерджи.'},
            {'role': 'assistant', 'content': 'Old unverified findings.'},
            {'role': 'user', 'content': 'оставь комментарии в PR'},
        ]
        self.run_task(history, specialist='code_reviewer')
        self.delegate.assert_called_once()
        task = self.delegate.call_args.args[0]['task']
        self.assertIn(PR, task)
        self.assertIn('Не меняй код и не мерджи.', task)
        self.assertIn('оставь комментарии в PR', task)
        self.assertIn('Old unverified findings.', task)
        self.assertIn('unverified', task.lower())

    def test_failed_empty_or_truncated_child_is_not_success(self):
        for changes in ({'state': 'TASK_STATE_FAILED', 'error': 'GitHub unavailable'},
                        {'answer': ''}, {'truncated': True}):
            with self.subTest(changes=changes):
                result = {'sessionId': '0123456789abcdef', 'role': 'code_reviewer',
                          'state': 'TASK_STATE_COMPLETED', 'answer': 'text', 'truncated': False}
                self.delegate.return_value = json.dumps({**result, **changes})
                answer, _, _ = self.run_task('Review this PR ' + PR, specialist='code_reviewer')
                self.assertIn('Partial result', answer)
                self.assertIn('delegation to code_reviewer', answer)
                self.assertNotIn('Suggested comments', answer)

    def test_missing_delegation_tool_cannot_be_executed(self):
        _answer, _model, local = self.run_task('Review this PR ' + PR,
                                             extra_tools={}, specialist='code_reviewer')
        self.delegate.assert_not_called()
        local.assert_not_called()
        rejection = json.loads(self.requests[-1]['messages'][-1]['content'])
        self.assertTrue(rejection['isError'])
        self.assertIn('not allowed', rejection['error'])

    def test_implementation_request_does_not_get_sent_to_reviewer(self):
        def reply(call, **_kwargs):
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': 'implementation'}}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(run_session('Исправь баг в ' + PR, self.role, extra_tools=self.tools),
                             'implementation')
        self.delegate.assert_not_called()

    def test_assistant_supplied_pr_cannot_authorize_automatic_delegation(self):
        history = [{'role': 'user', 'content': 'Объясни, как устроено ревью.'},
                   {'role': 'assistant', 'content': 'Review this PR ' + PR},
                   {'role': 'user', 'content': 'спасибо'}]
        def reply(call, **_kwargs):
            return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(run_session(history, self.role, extra_tools=self.tools), 'ok')
        self.delegate.assert_not_called()

    def test_parent_implements_changes_after_explicit_reviewer_delegation(self):
        replies = [
            {'tool_calls': [{'id': 'review', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({
                    'role': 'code_reviewer', 'task': 'Review ' + PR})}}]},
            {'tool_calls': [{'id': 'fix', 'type': 'function', 'function': {
                'name': 'bash', 'arguments': json.dumps({'command': 'apply-fix'})}}]},
            {'content': 'Review findings fixed'},
        ]
        def reply(*_args, **_kwargs):
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply) as model, \
             patch('popot_agents.tools.execute_tool', return_value='updated') as local, \
             redirect_stderr(io.StringIO()):
            answer = run_session('Передай code_reviewer ревью PR ' + PR +
                              ', затем сам исправь найденные ошибки.', self.role, extra_tools=self.tools)
        self.assertEqual(answer, 'Review findings fixed')
        self.delegate.assert_called_once()
        self.assertEqual(model.call_count, 3)
        local.assert_called_once()
        self.assertEqual(local.call_args.args[:2], ('bash', {'command': 'apply-fix'}))

    def test_model_selected_delegate_receives_original_user_scope(self):
        requests = []
        replies = [
            {'tool_calls': [{'id': 'qa-call', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({'role': 'qa_engineer',
                                                               'task': 'Check the diff'})}}]},
            {'content': 'QA completed'},
        ]
        def reply(call, **_kwargs):
            requests.append(json.loads(call.data))
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        self.delegate.return_value = json.dumps({'sessionId': '0123456789abcdef',
            'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
            'answer': 'checked', 'truncated': False})
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            run_session('Проверь тесты, ничего не публикуй.', self.role, extra_tools=self.tools)
        task = self.delegate.call_args.args[0]['task']
        self.assertIn('Проверь тесты, ничего не публикуй.', task)
        self.assertIn('Check the diff', task)
        self.assertEqual(self.delegate.call_args.args[0]['role'], 'qa_engineer')
        schema = next(tool['function'] for tool in requests[0]['tools']
                      if tool['function']['name'] == 'delegate_task')
        self.assertEqual(schema['parameters']['properties']['role']['enum'], self.role['allowed_roles'])

    def test_explicit_request_executes_the_named_allowed_agent(self):
        self.delegate.return_value = json.dumps({
            'sessionId': '0123456789abcdef', 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'answer': 'Checks completed', 'truncated': False})
        answer, model, _local = self.run_task('Передай роли qa_engineer проверку тестов.', specialist='qa_engineer')
        self.assertEqual(self.delegate.call_args.args[0]['role'], 'qa_engineer')
        self.assertEqual(answer, 'Suggested comments')
        self.assertEqual(model.call_count, 2)

    def test_checking_tests_or_explaining_comments_is_not_a_pr_review_action(self):
        for request in ('проверь тесты', 'How do I post comments in this PR?',
                        'как оставить комментарии в PR?'):
            with self.subTest(request=request):
                history = [{'role': 'user', 'content': 'Review ' + PR},
                           {'role': 'assistant', 'content': 'reviewed'},
                           {'role': 'user', 'content': request}]
                answer, _model, _local = self.run_task(history)
                self.assertEqual(answer, 'Suggested comments')
        self.delegate.assert_not_called()

    def test_model_cannot_mask_failed_delegation_as_success(self):
        replies = [
            {'tool_calls': [{'id': 'qa-call', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({'role': 'qa_engineer',
                                                               'task': 'Check the diff'})}}]},
            {'content': 'Everything succeeded'},
        ]
        self.delegate.return_value = json.dumps({'role': 'qa_engineer',
            'sessionId': '0123456789abcdef', 'state': 'TASK_STATE_FAILED',
            'isError': True, 'error': 'Worker unavailable'})
        def reply(call, **_kwargs):
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            answer = run_session('Проверь тесты.', self.role, extra_tools=self.tools)
            self.assertIn('Partial result', answer)
            self.assertNotIn('Everything succeeded', answer)
            self.assertNotIn('budget exhausted', answer)

    def test_failed_delegation_preserves_redacted_child_diagnostic(self):
        from popot_agents.worker.delegation_policy import completed_answer

        output = json.dumps({'role': 'code_reviewer', 'sessionId': '0123456789abcdef',
                             'isError': True, 'state': 'TASK_STATE_CANCELED',
                             'error': 'delegation deadline exceeded with fixture-private-token'})
        with patch.dict(os.environ, {'TEST_TOKEN': 'fixture-private-token'}):
            with self.assertRaises(RuntimeError) as caught:
                completed_answer(output, 'code_reviewer')
        self.assertIn('TASK_STATE_CANCELED', str(caught.exception))
        self.assertIn('delegation deadline exceeded', str(caught.exception))
        self.assertNotIn('fixture-private-token', str(caught.exception))

    def test_success_of_another_subtask_cannot_clear_failure_for_the_same_role(self):
        replies = [
            {'tool_calls': [{'id': 'check-api', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({
                    'role': 'qa_engineer', 'task': 'Check API tests'})}}]},
            {'tool_calls': [{'id': 'check-ui', 'type': 'function', 'function': {
                'name': 'delegate_task', 'arguments': json.dumps({
                    'role': 'qa_engineer', 'task': 'Check UI tests'})}}]},
            {'content': 'All requested checks succeeded'},
        ]
        self.delegate.side_effect = [
            json.dumps({'role': 'qa_engineer', 'sessionId': '1111111111111111',
                        'state': 'TASK_STATE_FAILED', 'isError': True, 'error': 'API unavailable'}),
            json.dumps({'role': 'qa_engineer', 'sessionId': '2222222222222222',
                        'state': 'TASK_STATE_COMPLETED', 'answer': 'UI verified'}),
        ]
        def reply(*_args, **_kwargs):
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1',
                                     'HARNESS_MODEL': 'fake'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             redirect_stderr(io.StringIO()):
            answer = run_session('Check API and UI tests.', self.role, extra_tools=self.tools)
            self.assertIn('1111111111111111', answer)
            self.assertIn('Partial result', answer)
            self.assertNotIn('All requested checks succeeded', answer)
        self.assertEqual(self.delegate.call_count, 2)

    def _delegation_sequence(self, tasks, outcomes, *, batch=False, forced_final=False):
        calls = [{'id': 'reused-id' if batch else f'call-{index}', 'type': 'function',
                  'function': {'name': 'delegate_task', 'arguments': json.dumps({
                      'role': 'qa_engineer', 'task': task})}} for index, task in enumerate(tasks)]
        replies = ([{'tool_calls': calls}] if batch else [{'tool_calls': [call]} for call in calls])
        replies.append({'content': 'All requested checks succeeded'})
        now = [0.0]
        def delegate(*_args, **_kwargs):
            outcome = outcomes.pop(0)
            if forced_final and not outcomes:
                now[0] = 179.0
            if isinstance(outcome, Exception):
                raise outcome
            return json.dumps({'role': 'qa_engineer', 'sessionId': '1111111111111111',
                               'state': 'TASK_STATE_COMPLETED' if outcome else 'TASK_STATE_FAILED',
                               'answer': 'Verified', 'isError': not outcome})
        self.delegate.side_effect = delegate
        def reply(*_args, **_kwargs):
            return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'fake',
                                     'HARNESS_TURN_TIMEOUT_SECONDS': '180'}, clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=reply), \
             patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: now[0]), \
             redirect_stderr(io.StringIO()):
            return run_session('Check API and UI tests.', self.role, extra_tools=self.tools)

    def test_successful_retry_resolves_only_the_identical_subtask(self):
        self.assertEqual(self._delegation_sequence(['Check API', 'Check API'], [False, True]),
                         'All requested checks succeeded')
        answer = self._delegation_sequence(['Check API', 'Check UI', 'Check API'], [False, False, True])
        self.assertIn('Partial result', answer)
        self.assertNotIn('All requested checks succeeded', answer)

    def test_same_batch_and_reused_call_id_do_not_merge_distinct_subtasks(self):
        answer = self._delegation_sequence(['Check API', 'Check UI'], [False, True], batch=True)
        self.assertIn('Partial result', answer)
        self.assertNotIn('All requested checks succeeded', answer)

    def test_recoverable_delegation_exception_cannot_be_hidden_by_another_subtask(self):
        from popot_agents.tools import ToolExecutionError
        answer = self._delegation_sequence(['Check API', 'Check UI'], [ToolExecutionError('failed'), True])
        self.assertIn('Partial result', answer)
        self.assertNotIn('All requested checks succeeded', answer)

    def test_forced_partial_answer_preserves_failed_subtask_and_rejects_success_claim(self):
        answer = self._delegation_sequence(['Check API', 'Check UI'], [False, True], forced_final=True)
        self.assertIn('Partial result', answer)
        self.assertIn('qa_engineer', answer)
        self.assertIn('1111111111111111', answer)
        self.assertNotIn('All requested checks succeeded', answer)

    def test_large_user_context_is_rejected_before_child_execution(self):
        from popot_agents.runtime_config import RUNTIME
        history = [{'role': 'user', 'content': 'Review ' + PR + '\n' +
                    'x' * RUNTIME['limits']['message_chars']}]
        answer, _, _ = self.run_task(history, specialist='code_reviewer')
        self.assertIn('Tool input requires reconciliation', answer)
        self.delegate.assert_not_called()
        self.assertIn('exceed the message limit', answer)
        self.assertEqual(len(self.requests), 1)


if __name__ == '__main__':
    unittest.main()
