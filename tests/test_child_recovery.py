import json
import unittest
from unittest.mock import Mock, patch

from tests import test_agent_reliability as reliability


class ChildRecoveryTests(unittest.TestCase):
    run_sequence = reliability.AgentReliabilityTests.run_sequence
    result = staticmethod(reliability.AgentReliabilityTests.result)

    def test_user_update_unlocks_only_one_retry_per_stalled_child(self):
        role = 'backend_engineer'
        first = {'id': 'first', 'message': 'Apply the scoped correction now'}
        second = {'id': 'second', 'message': 'Use the corrected filename'}
        for updates, expected in (([first], 1), ([first, second], 2)):
            with self.subTest(expected=expected):
                state = self.checkpoint('inspection_loop', role)
                child = state['failed_delegations'][0][1]
                delegate = Mock(return_value=json.dumps({
                    'sessionId': child['session_id'], 'role': role, 'state': 'TASK_STATE_COMPLETED',
                    'outcome': child['outcome'], 'resumable': True, 'answer': 'Stopped without changes'}))
                calls = []
                for index in range(6):
                    call = self.continuation()
                    fn = call['tool_calls'][0]['function']
                    fn['arguments'] = fn['arguments'].replace('qa_engineer', role)
                    call['tool_calls'][0]['id'] = f'resume{index}'
                    calls.append(call)
                with patch('popot_agents.worker.pi_session._pending_interventions',
                           side_effect=[[first]] + [updates] * 6):
                    _, state, _ = self.run_sequence(calls, delegate=delegate, state=state,
                                                    delegation_roles=(role,))
                self.assertEqual(delegate.call_count, expected)
                self.assertEqual(state['child_recoveries'], {child['session_id']: expected})
                self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_exhausted_loop_reports_limit_instead_of_requesting_more_input(self):
        state = self.checkpoint('inspection_loop')
        state['child_recoveries'] = {'a' * 16: 4}
        delegate = Mock()
        _, state, _ = self.run_sequence([self.continuation(), self.continuation()],
                                        delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertIn('recovery limit reached', state['outcome']['errors'][0])

    def test_explicit_verification_continuation_accepts_uppercase_sha(self):
        revision = 'b' * 40
        state = self.checkpoint('workflow_no_progress')
        child = state['failed_delegations'][0][1]
        child['target_revision'] = revision
        child['outcome']['revision'] = revision
        delegate = Mock(return_value=self.completed(revision))
        _, state, _ = self.run_sequence([
            self.continuation(revision.upper()), self.result(), self.result('partial', remaining=['check'])],
            delegate=delegate, state=state)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['_scope_revision'], revision)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_explicit_correction_can_resume_implementation_at_reported_revision(self):
        role = 'backend_engineer'
        state = self.checkpoint('workflow_no_progress', role)
        child = state['failed_delegations'][0][1]
        child['target_revision'] = child['outcome']['revision'] = 'b' * 40
        call = self.continuation()
        call['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': role, 'session_id': child['session_id'], 'stage': 'subtask',
            'scope': 'subtask', 'work_key': 'fix-parser', 'task': 'Correct the parser and test it'})
        delegate = Mock(return_value=self.completed().replace('qa_engineer', role))
        _, state, _ = self.run_sequence([call, self.result()], delegate=delegate, state=state,
                                        delegation_roles=(role,))
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], child['session_id'])
        self.assertEqual(state['child_recoveries'], {child['session_id']: 1})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_stalled_correction_requires_a_changed_assignment_in_the_same_workspace(self):
        role = 'frontend_engineer'
        revision = 'b' * 40
        for case in ('same_task', 'spent', 'conflicting_target', 'conflicting_report',
                     'only_reported', 'invalid_revision', 'other_loop', 'read_only_assessment'):
            with self.subTest(case=case):
                state = self.checkpoint('workflow_no_progress', role)
                key, child = state['failed_delegations'][0]
                key[1] = 'verify layout\nTarget revision: ' + revision
                child['target_revision'] = child['outcome']['revision'] = revision
                args = {'role': role, 'task': 'Correct the layout', 'session_id': child['session_id']}
                if case == 'same_task':
                    args['task'] = ' verify\n layout '
                elif case == 'spent':
                    state['child_recoveries'] = {child['session_id']: 1}
                elif case == 'conflicting_target':
                    args['revision'] = 'c' * 40
                elif case == 'conflicting_report':
                    child['outcome']['revision'] = 'c' * 40
                elif case == 'only_reported':
                    del child['target_revision']
                elif case == 'invalid_revision':
                    child['target_revision'] = child['outcome']['revision'] = 'short'
                elif case == 'other_loop':
                    child['outcome']['reason'] = 'inspection_loop'
                elif case == 'read_only_assessment':
                    key[1:] = ['pr_readiness', 'team/repo', 42, revision, 'none', 0, False]
                call = self.continuation()
                call['tool_calls'][0]['function']['arguments'] = json.dumps(args)
                delegate = Mock()
                _, state, _ = self.run_sequence([call], delegate=delegate, state=state,
                                                delegation_roles=(role,))
                delegate.assert_not_called()
                self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_scoped_correction_suggests_missing_id_before_dispatch(self):
        role = 'frontend_engineer'
        state = self.checkpoint('workflow_no_progress', role)
        child = state['failed_delegations'][0][1]
        child['target_revision'] = child['outcome']['revision'] = 'b' * 40
        args = {'role': role, 'task': 'Correct the layout'}
        calls = [{'tool_calls': [{'id': name, 'function': {
            'name': 'delegate_task', 'arguments': json.dumps(arguments)}}]}
            for name, arguments in [('fresh', args), ('resume', dict(args, session_id=child['session_id']))]]
        delegate = Mock(return_value=self.completed().replace('qa_engineer', role))
        _, state, bodies = self.run_sequence([*calls, self.result()], delegate=delegate, state=state,
                                             delegation_roles=(role,))
        hint = json.loads(bodies[1]['messages'][-1]['content'])
        self.assertEqual(hint['code'], 'child_continuation_required')
        self.assertEqual(hint['required_arguments'], {'role': role, 'session_id': child['session_id']})
        delegate.assert_called_once()
        self.assertEqual(state['child_recoveries'], {child['session_id']: 1})

    def test_denied_backend_loop_cannot_be_retried_by_omitting_session_id(self):
        role = 'backend_engineer'
        for reason in ('inspection_loop', 'repeated_read_loop', 'tool_loop_detected',
                       'output_read_loop', 'workflow_no_progress'):
            with self.subTest(reason=reason):
                delegate = Mock()
                calls = []
                for index, task in enumerate(('Continue the fix', 'Start a new patch', 'Try again')):
                    args = {'role': role, 'task': task}
                    if index != 1:
                        args['session_id'] = 'a' * 16
                    calls.append({'tool_calls': [{'id': str(index), 'function': {
                        'name': 'delegate_task', 'arguments': json.dumps(args)}}]})
                _, state, bodies = self.run_sequence(calls, delegate=delegate, delegation_roles=(role,),
                                                     state=self.checkpoint(reason, role))
                delegate.assert_not_called()
                receipts = [json.loads(m['content']) for m in state['messages'] if m['role'] == 'tool']
                self.assertEqual([r['code'] for r in receipts], ['child_recovery_denied'])
                self.assertTrue(all(not r['retryable'] and not r['executed'] for r in receipts))
                self.assertEqual(len(bodies), 1)
                self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
                self.assertIn('artifact already written', state['outcome']['evidence'])

    def test_unscoped_analysis_stops_on_first_denied_inspection_retry(self):
        role = 'analyst'
        state = self.checkpoint('inspection_loop', role)
        delegate = Mock()
        context = {'authorization': ['Compare the quarterly reports']}
        calls = [{'tool_calls': [{'id': field, 'function': {'name': 'delegate_task',
            'arguments': json.dumps({'role': role, 'task': 'Apply the fix', 'stage': 'subtask',
                                     field: 'a' * 16})}}]} for field in ('session_id', 'replaces_session_id')]
        _, state, bodies = self.run_sequence(calls, delegate=delegate, state=state,
                                            delegation_roles=(role,), run_context=context)
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertIn('artifact already written', state['outcome']['evidence'])
        self.assertIn('no progress', state['outcome']['errors'][0])

    def test_resumed_run_can_continue_an_inspection_loop_in_the_same_workspace(self):
        state = self.checkpoint('inspection_loop', 'backend_engineer')
        delegate = Mock(return_value=self.completed().replace('qa_engineer', 'backend_engineer'))
        fresh = reliability.AgentReliabilityTests.delegate_call()
        resume = self.continuation()
        for call in (fresh, resume):
            fn = call['tool_calls'][0]['function']
            fn['arguments'] = fn['arguments'].replace('qa_engineer', 'backend_engineer')
        _, state, bodies = self.run_sequence([fresh, resume, self.result()], delegate=delegate, state=state,
            delegation_roles=('backend_engineer',), run_context={'resumed_from': 'prior-run'})
        hint = next(json.loads(m['content']) for m in bodies[1]['messages'] if m['role'] == 'tool')
        self.assertEqual(hint['code'], 'child_continuation_required')
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})

    def test_dirty_handoff_gets_one_same_session_recovery_within_existing_limit(self):
        sid = 'a' * 16
        role = 'backend_engineer'
        state = self.checkpoint('inspection_loop', role)
        state['child_recoveries'] = {sid: 2}
        child = state['failed_delegations'][0][1]
        child['outcome']['handoff_error'] = 'repository_dirty'
        delegate = Mock(return_value=json.dumps({
            'sessionId': sid, 'role': role, 'state': 'TASK_STATE_COMPLETED',
            'outcome': child['outcome'], 'resumable': True, 'answer': 'Still blocked'}))

        def resume():
            return {'tool_calls': [{'id': 'save', 'function': {'name': 'delegate_task',
                'arguments': json.dumps({'role': role, 'session_id': sid, 'task': 'Finish the edits'})}}]}

        _, state, _ = self.run_sequence([resume(), self.result('partial', remaining=['Check edits'])],
            delegate=delegate, state=state, delegation_roles=(role,))
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], sid)
        self.assertIn('local checkpoint', delegate.call_args.args[0]['task'])
        self.assertEqual(state['child_recoveries'], {sid: 3})
        _, state, _ = self.run_sequence([resume()], delegate=delegate, state=state, delegation_roles=(role,))
        delegate.assert_called_once()
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_dirty_handoff_cannot_override_recovery_limit(self):
        state = self.checkpoint('inspection_loop', 'backend_engineer')
        state['child_recoveries'] = {'a' * 16: 4}
        state['failed_delegations'][0][1]['outcome']['handoff_error'] = 'repository_dirty'
        delegate = Mock()
        call = self.continuation()
        fn = call['tool_calls'][0]['function']
        fn['arguments'] = fn['arguments'].replace('qa_engineer', 'backend_engineer')
        _, state, _ = self.run_sequence([call], delegate=delegate, state=state,
                                        delegation_roles=('backend_engineer',))
        delegate.assert_not_called()
        self.assertIn('recovery limit reached', state['outcome']['errors'][0])

    def dependency_continuation(self, dependencies=None):
        return {'tool_calls': [{'id': 'continue-by-dependency', 'function': {
            'name': 'delegate_task', 'arguments': json.dumps({'role': 'qa_engineer',
                'task': 'Read back the existing artifact; preserve earlier writes',
                'depends_on': ['a' * 16] if dependencies is None else dependencies})}}]}

    def test_loop_cannot_be_restarted_by_rephrasing_the_assignment(self):
        for reason in ('workflow_no_progress', 'inspection_loop', 'repeated_read_loop'):
            with self.subTest(reason=reason):
                state = self.checkpoint(reason, 'backend_engineer')
                call = self.continuation()
                fn = call['tool_calls'][0]['function']
                fn['arguments'] = fn['arguments'].replace('qa_engineer', 'backend_engineer')
                delegate = Mock(return_value=self.completed().replace('qa_engineer', 'backend_engineer'))
                _, state, _ = self.run_sequence([call, self.result('partial', remaining=['check'])],
                    delegate=delegate, state=state, delegation_roles=('backend_engineer',))
                delegate.assert_not_called()
                self.assertEqual(state['failed_delegations'][0][1]['outcome']['reason'], reason)

    def test_dependency_on_budget_exhausted_child_requires_explicit_continuation(self):
        delegate = Mock(return_value=self.completed())
        _, state, bodies = self.run_sequence([self.dependency_continuation(), self.continuation(), self.result()],
            delegate=delegate, state=self.checkpoint())
        self.assertIn('child_continuation_required', str(bodies[1]['messages']))
        delegate.assert_called_once()
        arguments = delegate.call_args.args[0]
        self.assertEqual(arguments['session_id'], 'a' * 16)
        self.assertNotIn('depends_on', arguments)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})
        self.assertEqual(state['failed_delegations'], [])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_dependency_continuation_does_not_bypass_recovery_limits_or_real_blockers(self):
        for reason, used, dependencies in (
            ('workflow_turn_limit', 2, ['a' * 16]),
            ('permission_required', 0, ['a' * 16]),
            ('workflow_no_progress', 0, ['a' * 16]),
            ('workflow_turn_limit', 0, ['a' * 16, 'b' * 16]),
            ('workflow_turn_limit', 0, ['b' * 16]),
        ):
            with self.subTest(reason=reason, used=used, dependencies=dependencies):
                state = self.checkpoint(reason)
                state['child_recoveries'] = {'a' * 16: used}
                delegate = Mock(side_effect=AssertionError('No new sandbox or unsafe recovery'))
                _, state, _ = self.run_sequence([self.dependency_continuation(dependencies),
                    self.result('partial', remaining=['reconcile existing child']),
                    self.result('partial', remaining=['reconcile existing child'])],
                    delegate=delegate, state=state)
                delegate.assert_not_called()
                self.assertEqual(state['child_recoveries']['a' * 16], used)
                self.assertEqual(state['failed_delegations'][0][1]['session_id'], 'a' * 16)

    def test_dependency_schema_lists_only_successfully_completed_children(self):
        delegate = Mock()
        _, _, bodies = self.run_sequence([self.result('partial', remaining=['reconcile child']),
            self.result('partial', remaining=['reconcile child'])],
            delegate=delegate, state=self.checkpoint())
        properties = next(t for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')\
            ['function']['parameters']['properties']
        self.assertNotIn('depends_on', properties)
        self.assertEqual(properties['session_id']['enum'], ['a' * 16])

    def test_successful_dependency_stays_a_new_task_prerequisite(self):
        checkpoint = self.checkpoint()
        checkpoint['failed_delegations'] = []
        checkpoint['completed_delegations'] = {'a' * 16: json.loads(self.completed())}
        child = json.loads(self.completed())
        child['sessionId'] = 'b' * 16
        delegate = Mock(return_value=json.dumps(child))
        _, state, bodies = self.run_sequence([self.dependency_continuation(), self.result()],
            delegate=delegate, state=checkpoint)
        delegate.assert_called_once()
        self.assertNotIn('session_id', delegate.call_args.args[0])
        self.assertEqual(delegate.call_args.args[0]['depends_on'], ['a' * 16])
        properties = next(t for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')\
            ['function']['parameters']['properties']
        self.assertEqual(properties['depends_on']['items']['enum'], ['a' * 16])
        self.assertFalse(state['child_recoveries'])

    def test_partial_report_can_resume_a_recoverable_child_before_yielding(self):
        delegate = Mock(return_value=self.completed())
        _, state, bodies = self.run_sequence([
            self.result('partial', remaining=['Read back the artifact']),
            self.continuation(), self.result()], delegate=delegate, state=self.checkpoint())
        delegate.assert_called_once()
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(state['resolved_delegations']), 1)
        self.assertTrue(bodies[1].get('tools'))
        for body in bodies[1:]:
            self.assertEqual(sum(m.get('content', '').startswith('The proposed answer is incomplete.')
                                 for m in body['messages'] if m['role'] == 'system'), 1)

    def test_partial_recovery_guidance_is_bounded_when_the_model_does_not_act(self):
        delegate = Mock()
        _, state, bodies = self.run_sequence([
            self.result('partial', remaining=['Read back the artifact']),
            self.result('partial', remaining=['Read back the artifact'])],
            delegate=delegate, state=self.checkpoint())
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 2)
        self.assertEqual(state['outcome']['reason'], 'child_recovery_required')

    def test_partial_does_not_retry_a_real_child_blocker(self):
        delegate = Mock()
        _, state, bodies = self.run_sequence([self.result('partial', remaining=['Obtain access'])],
            delegate=delegate, state=self.checkpoint('permission_required'))
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['status'], 'blocked')

    def test_missing_session_id_suggests_one_verification_child_without_resuming_it(self):
        revision = 'b' * 40
        state = self.checkpoint('workflow_no_progress')
        child = state['failed_delegations'][0][1]
        child['target_revision'] = revision
        child['outcome']['revision'] = revision
        call = self.continuation(revision)
        arguments = json.loads(call['tool_calls'][0]['function']['arguments'])
        del arguments['session_id']
        arguments['stage'] = 'subtask'
        call['tool_calls'][0]['function']['arguments'] = json.dumps(arguments)
        delegate = Mock(return_value=self.completed(revision))
        _, state, bodies = self.run_sequence([call, self.continuation(revision), self.result()],
                                              delegate=delegate, state=state)
        self.assertIn('child_continuation_required', str(bodies[1]['messages']))
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(delegate.call_args.args[0]['_scope_revision'], revision)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_verification_continuation_can_use_observed_revision_when_argument_is_missing(self):
        revision = 'b' * 40
        state = self.checkpoint('workflow_no_progress')
        state['failed_delegations'][0][1]['target_revision'] = revision
        call = self.continuation()
        call['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'stage': 'subtask', 'task': 'Run the one failed CI test again',
            'session_id': 'a' * 16})
        delegate = Mock(return_value=self.completed(revision))
        with patch('popot_agents.worker.pi_session.acceptance_revision', return_value=revision):
            self.run_sequence([call, self.result()], delegate=delegate, state=state)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(delegate.call_args.args[0]['_scope_revision'], revision)

    def test_new_verification_key_cannot_resume_a_different_assignment_on_the_same_sha(self):
        state = self.checkpoint('workflow_no_progress')
        revision = 'b' * 40
        key, child = state['failed_delegations'][0]
        child['target_revision'] = child['outcome']['revision'] = revision
        key.extend(['billing', json.dumps(['subtask', revision, None, None])])
        request = self.continuation(revision)
        request['tool_calls'][0]['function']['arguments'] = json.dumps({
            'role': 'qa_engineer', 'task': 'Check exports', 'work_key': 'exports', 'revision': revision})
        delegate = Mock(return_value=self.completed(revision).replace('a' * 16, 'c' * 16))
        partial = self.result('partial', remaining=['Reconcile billing'])
        _, saved, _ = self.run_sequence([request, partial, partial], delegate=delegate, state=state)
        self.assertNotIn('session_id', delegate.call_args.args[0])
        self.assertEqual(saved['failed_delegations'][0][1]['session_id'], 'a' * 16)
        self.assertIn('c' * 16, saved['completed_delegations'])

    def test_missing_session_id_does_not_guess_at_scope_or_repeat_recovery(self):
        revision = 'b' * 40
        for case in ('same_task', 'different_revision', 'wrong_checkout', 'ambiguous', 'already_recovered'):
            with self.subTest(case=case):
                state = self.checkpoint('workflow_no_progress')
                child = state['failed_delegations'][0][1]
                child['target_revision'] = revision
                if case == 'wrong_checkout':
                    child['outcome']['revision'] = 'd' * 40
                if case == 'ambiguous':
                    state['failed_delegations'].append([['qa_engineer', 'Verify a second task'],
                                                       {**child, 'session_id': 'c' * 16}])
                if case == 'already_recovered':
                    state['child_recoveries'] = {'a' * 16: 1}
                call = self.continuation()
                call['tool_calls'][0]['function']['arguments'] = json.dumps({
                    'role': 'qa_engineer', 'stage': 'subtask',
                    'task': ' verify\n' if case == 'same_task' else 'Run the one failed CI test again',
                    'revision': 'd' * 40 if case == 'different_revision' else revision})
                delegate = Mock()
                self.run_sequence([call, call, call], delegate=delegate, state=state)
                delegate.assert_not_called()

    def test_final_fallback_after_503_yields_for_recovery_in_the_same_child(self):
        import io
        from urllib.error import HTTPError

        from popot_agents.runtime_config import RUNTIME

        def unavailable():
            raise HTTPError('http://fake/v1/chat/completions', 503, 'unavailable', {}, io.BytesIO())

        delegate = Mock(return_value=self.completed())
        with patch.dict(RUNTIME['model'], request_retries=1), \
                patch('popot_agents.worker.model_transport.time.sleep'):
            _, state, bodies = self.run_sequence([unavailable, unavailable,
                self.result('partial', remaining=['Preserve local changes and verify tests'])],
                delegate=delegate, state=self.outage_checkpoint())
        delegate.assert_not_called()
        self.assertTrue(bodies[0]['tools'])
        self.assertEqual(bodies[-1]['tool_choice'], 'none')
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'child_recovery_required')
        self.assertIn('model endpoint returned HTTP 503', state['outcome']['errors'])
        self.assertIn('artifact already written', state['outcome']['evidence'])

        _, state, bodies = self.run_sequence([
            self.result('partial', remaining=['Preserve local changes and verify tests']),
            self.continuation(), self.result()], delegate=delegate, state=state)
        self.assertTrue(bodies[1]['tools'])
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})
        self.assertEqual(state['failed_delegations'], [])

    def test_child_reconnects_in_the_same_session_after_model_timeout(self):
        state = self.outage_checkpoint()
        child = state['failed_delegations'][0][1]
        child['outcome']['errors'] = [
            'model request timed out (round=3, socket timeout=62.4s, elapsed=62.4s, attempt=1/9)',
            'Insufficient model request budget']
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.result('partial', remaining=['Resume verification']),
            self.continuation(), self.result()],
            delegate=delegate, state=state)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_partial_checkpoint_keeps_recovery_when_another_child_is_blocked(self):
        state = self.outage_checkpoint()
        state['failed_delegations'].extend(self.checkpoint('workflow_no_progress',
                                                         role='code_reviewer')['failed_delegations'])
        state['failed_delegations'][-1][1]['session_id'] = 'c' * 16
        delegate = Mock()
        clock = [0]

        def partial():
            clock[0] = 890
            return self.result('partial', remaining=['Resume verification'])

        answer, state, _ = self.run_sequence([partial], delegate=delegate, state=state, clock=clock)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'child_recovery_required')
        self.assertIn('code_reviewer', answer)
        self.assertIn('a' * 16, ' '.join(state['outcome']['remaining_work']))
        delegate.assert_not_called()

    def test_outage_recovery_is_bounded(self):
        state = self.outage_checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.continuation(),
            self.result('partial', remaining=['Reconcile the child checkpoint'])],
            delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_second_outage_continuation_requires_new_tool_output(self):
        from popot_agents.child_results import child_recovery_allowed

        for changed in (False, True):
            with self.subTest(changed=changed):
                failure = self.outage_checkpoint()['failed_delegations'][0][1]
                failure['previous_failure'] = {'outcome': {'evidence': [self.tool_receipt('old', 'a')]}}
                failure['outcome']['evidence'] = [self.tool_receipt('new', 'b' if changed else 'a')]
                failure['outcome']['errors'].append('model returned an invalid final result: invalid_json')
                self.assertEqual(child_recovery_allowed(failure, 1, 2), changed)
                self.assertFalse(child_recovery_allowed(failure, 2, 2))

    def test_repeated_pure_provider_outage_can_use_one_remaining_recovery(self):
        state = self.outage_checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        child = state['failed_delegations'][0][1]
        child['outcome']['errors'] = ['model endpoint returned HTTP 503']
        child['outcome']['evidence'] = [self.tool_receipt('original', 'a')]
        child['previous_failure'] = {'role': child['role'], 'session_id': child['session_id'],
                                     'outcome': {**child['outcome']}}
        child['previous_recovery_receipts'] = ['mcp__github__get_file_contents:' + 'a' * 64]
        delegate = Mock(return_value=self.completed())

        _, state, _ = self.run_sequence([self.continuation(), self.result()], delegate=delegate, state=state)

        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 2})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_pure_provider_outage_extension_is_bounded_by_its_own_attempt_and_role_limit(self):
        from popot_agents.child_results import child_recovery_allowed

        child = self.outage_checkpoint()['failed_delegations'][0][1]
        child['outcome']['errors'] = ['model endpoint returned HTTP 503']
        child['previous_failure'] = {'outcome': {**child['outcome']}}
        self.assertTrue(child_recovery_allowed(child, 1, 3))
        self.assertFalse(child_recovery_allowed(child, 2, 3))
        self.assertFalse(child_recovery_allowed(child, 1, 1))
        child['previous_failure']['outcome']['errors'] = [*child['outcome']['errors'], 'permission required']
        self.assertFalse(child_recovery_allowed(child, 1, 3))

    def test_outage_with_invalid_final_json_reopens_the_same_child(self):
        state = self.outage_checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        child = state['failed_delegations'][0][1]
        child['previous_failure'] = {'role': 'qa_engineer', 'session_id': 'a' * 16,
            'outcome': {'evidence': [self.tool_receipt('prior', 'a')]}}
        child['outcome']['evidence'] = [self.tool_receipt('latest', 'b')]
        child['outcome']['errors'].append('model returned an invalid final result: invalid_json')
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.result('partial', remaining=['Reconcile the child checkpoint']),
            self.continuation(), self.result()], delegate=delegate, state=state)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 2})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_outage_progress_survives_the_child_turn_limit(self):
        state = self.outage_checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        child = state['failed_delegations'][0][1]
        child['previous_failure'] = {'role': 'qa_engineer', 'session_id': 'a' * 16,
            'outcome': {'reason': 'workflow_no_progress', 'evidence': [self.tool_receipt('prior', 'a')]}}
        child['outcome'].update(reason='workflow_turn_limit', evidence=[self.tool_receipt('latest', 'b')])
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.continuation(), self.result()], delegate=delegate, state=state)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.args[0]['session_id'], 'a' * 16)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 2})
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_denied_recovery_and_fresh_assignment_preserve_the_child_report(self):
        state = self.checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        delegate = Mock()
        fresh = reliability.AgentReliabilityTests.delegate_call()
        answer, state, _ = self.run_sequence([
            self.continuation(), fresh, self.continuation(),
        ], delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')
        self.assertIn('artifact already written', state['outcome']['evidence'])
        self.assertIn('Read back the artifact', state['outcome']['remaining_work'])
        from popot_agents.runtime_config import RUNTIME
        limit = RUNTIME['workflow']['max_child_recoveries']
        self.assertIn(f'1 of {limit}', ' '.join(state['outcome']['errors']))
        self.assertIn('a' * 16, answer)
        receipts = [json.loads(message['content']) for message in state['messages'] if message['role'] == 'tool']
        self.assertEqual([receipt['code'] for receipt in receipts], ['child_recovery_denied'] * 2)
        self.assertTrue(all(receipt['retryable'] is False for receipt in receipts))
        self.assertEqual([receipt['recoveries_used'] for receipt in receipts], [1, 1])
        self.assertEqual([receipt['session_id'] for receipt in receipts], ['a' * 16] * 2)

    def test_repeated_recovery_denial_does_not_stop_an_independent_tool(self):
        state = self.checkpoint()
        state['child_recoveries'] = {'a' * 16: 2}
        delegate = Mock()
        mixed_batch = self.continuation()
        mixed_batch['tool_calls'].append({'id': 'independent', 'function': {
            'name': 'calculate', 'arguments': '{"expression":"2+2"}'}})
        _, state, bodies = self.run_sequence([self.continuation(), mixed_batch,
            self.result('partial', remaining=['Review independent evidence'])], delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[-1]['messages'][-1]['content'], '4')
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_outage_recovery_ignores_replayed_receipts_and_archived_output(self):
        from popot_agents.child_results import ChildResults, child_recovery_allowed

        state = self.outage_checkpoint()
        child = state['failed_delegations'][0][1]
        child['previous_failure'] = {'outcome': {'evidence': [self.tool_receipt('first', 'a')]}}
        child['outcome']['evidence'] = [self.tool_receipt('second', 'b')]
        results = ChildResults(state)
        session_id = child['session_id']
        pending = {'sessionId': session_id, 'role': 'qa_engineer', 'state': 'TASK_STATE_WORKING', 'pending': True}
        results.record_response(('qa_engineer', 'Continue inspection'), json.dumps(pending), session_id=session_id)
        latest = {**child['outcome'], 'evidence': [
            self.tool_receipt('repeat', 'b'),
            self.tool_receipt('archive', 'c').replace('read current source', '{"context_compacted": true}'),
        ]}
        results.deliver_reports({session_id: {**pending, 'state': 'TASK_STATE_COMPLETED', 'pending': False,
            'resumable': True, 'answer': 'Provider failed', 'outcome': latest}})
        current = next(iter(results.failed.values()))
        self.assertFalse(child_recovery_allowed(current, 2, 3))

    @staticmethod
    def tool_receipt(call_id, digest):
        return f'Tool receipt mcp__github__get_file_contents ({call_id}); ' \
            f'outcome requires interpretation: read current source [sha256={digest * 64}]'

    def test_outage_alone_does_not_override_a_permission_blocker(self):
        state = self.outage_checkpoint()
        state['failed_delegations'][0][1]['outcome']['errors'].append('GitHub HTTP 403: permission required')
        delegate = Mock()
        _, state, bodies = self.run_sequence([
            self.result('partial', remaining=['Obtain GitHub access'])], delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['reason'], 'delegated_task_blocked')

    def test_partial_does_not_spend_the_final_reserve_on_child_recovery(self):
        clock = [0]
        def partial():
            clock[0] = 890
            return self.result('partial', remaining=['Read back the artifact'])
        delegate = Mock()
        _, state, bodies = self.run_sequence([partial], delegate=delegate,
            clock=clock, state=self.checkpoint())
        delegate.assert_not_called()
        self.assertEqual(len(bodies), 1)
        self.assertEqual(state['outcome']['reason'], 'child_recovery_required')

    def test_continuation_replaces_obsolete_budget_instructions(self):
        context = {'run_id': 'a' * 32, 'budget': {'workflow_seconds_remaining': 1000,
                   'implementation_seconds_remaining': 500, 'implementation_limited': True}}
        _, state, _ = self.run_sequence([self.result('partial', remaining=['verify'])],
                                         run_context=context)
        context['budget'] = {'workflow_seconds_remaining': 600,
                             'implementation_seconds_remaining': 0, 'implementation_limited': False}
        _, _, bodies = self.run_sequence([self.result()], state=state, run_context=context)
        budgets = [message['content'] for message in bodies[0]['messages']
                   if message['role'] == 'system'
                   and message['content'].startswith('Server-managed workflow budget')]
        self.assertEqual(len(budgets), 1)
        self.assertIn('"workflow_seconds_remaining": 600', budgets[0])

    def test_malformed_child_check_claims_cannot_unlock_recovery(self):
        from popot_agents.child_results import budget_recovery_allowed
        receipt = {'kind': 'checks', 'source': 'tool_result', 'status': 'passed', 'revision': 'b' * 40,
            'commandSha256': 'd' * 64, 'outputSha256': 'e' * 64, 'summary': '3 passed', 'exitCode': 0}
        malformed = [[{**receipt, field: value}] for field, value in (
            ('status', []), ('summary', []), ('revision', {}), ('outputSha256', 'invalid'), ('exitCode', '0'))]
        for checks in (None, '3 passed', {}, [None], *malformed):
            with self.subTest(checks=checks):
                failure = self.checkpoint()['failed_delegations'][0][1]
                failure['outcome']['checks'] = checks
                self.assertFalse(budget_recovery_allowed(failure, 1, 2))

    def test_role_can_keep_a_smaller_recovery_limit(self):
        state = self.checkpoint()
        state['child_recoveries'] = {'a' * 16: 1}
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([
            self.continuation(), self.result('partial', remaining=['verify'])],
            delegate=delegate, state=state,
            role={'name': 'planner', 'tools': [], 'coordination': {'max_child_recoveries': 1}})
        delegate.assert_not_called()
        self.assertEqual(state['outcome']['status'], 'blocked')

    def test_second_budget_recovery_requires_new_tool_observed_checks(self):
        from popot_agents.runtime_config import RUNTIME
        for progress in (False, True):
            with self.subTest(progress=progress):
                checkpoint = self.checkpoint()
                checkpoint['child_recoveries'] = {'a' * 16: 1}
                failure = checkpoint['failed_delegations'][0][1]
                receipt = {'kind': 'checks', 'source': 'tool_result', 'status': 'passed',
                    'revision': 'b' * 40, 'commandSha256': 'd' * 64,
                    'outputSha256': 'e' * 64, 'summary': '3 passed', 'exitCode': 0}
                failure['previous_failure'] = {'role': 'qa_engineer', 'session_id': 'a' * 16,
                    'outcome': {**failure['outcome'], 'checks': [receipt]}}
                failure['outcome']['checks'] = [{**receipt, 'callId': 'repeated-command',
                    'outputSha256': 'f' * 64, 'summary': '4 passed' if progress else '3 passed'}]
                delegate = Mock(return_value=self.completed())
                with patch.dict(RUNTIME['workflow'], max_child_recoveries=2):
                    _, state, _ = self.run_sequence([
                        self.result('partial', remaining=['Read back the artifact']),
                        self.continuation('b' * 40), self.result('partial', remaining=['verify'])],
                        delegate=delegate, state=checkpoint)
                self.assertEqual(delegate.call_count, int(progress))
                self.assertEqual(state['child_recoveries']['a' * 16], 2 if progress else 1)
                self.assertEqual(bool(state.get('resolved_delegations')), progress)

    def test_exhausted_configured_recovery_budget_still_blocks(self):
        from popot_agents.runtime_config import RUNTIME
        state = self.checkpoint()
        state['child_recoveries'] = {'a' * 16: 2}
        delegate = Mock(return_value=self.completed())
        with patch.dict(RUNTIME['workflow'], max_child_recoveries=2):
            _, state, _ = self.run_sequence([
                self.continuation(), self.result('partial', remaining=['verify'])],
                delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertEqual(state['outcome']['status'], 'blocked')

    def checkpoint(self, reason='workflow_turn_limit', role='qa_engineer'):
        return {'messages': [{'role': 'user', 'content': 'Verify the existing artifact'}],
                'outcome': {'status': 'partial'},
                'failed_delegations': [[[role, 'verify'], {
                    'role': role, 'session_id': 'a' * 16, 'status': 'blocked',
                    'resumable': True, 'pending': False, 'error': 'Child incomplete',
                    'outcome': {'status': 'blocked', 'reason': reason,
                                'evidence': ['artifact already written'],
                                'remaining_work': ['Read back the artifact'], 'errors': []}}]]}

    def outage_checkpoint(self):
        from popot_agents.artifacts import artifact_error_message

        state = self.checkpoint('workflow_no_progress')
        state['outcome']['reason'] = 'child_pending'
        state['failed_delegations'][0][1]['outcome']['errors'] = [
            'model endpoint returned HTTP 503',
            'Artifact export failed: ' + artifact_error_message('repository_dirty')]
        return state

    def continuation(self, revision=None):
        arguments = {'role': 'qa_engineer', 'session_id': 'a' * 16,
                     'task': 'Read back the artifact; preserve existing writes'}
        if revision:
            arguments['revision'] = revision
        return {'tool_calls': [{'id': 'resume', 'function': {
            'name': 'delegate_task', 'arguments': json.dumps(arguments)}}]}

    def completed(self, revision='b' * 40, evidence=None):
        return json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
                           'state': 'TASK_STATE_COMPLETED', 'answer': 'Artifact verified',
                           'outcome': {'status': 'completed', 'revision': revision,
                                       'evidence': ['read-back verified'] if evidence is None else evidence,
                                       'remaining_work': [], 'errors': []}})

    def test_missing_saved_workspace_prevents_child_recovery(self):
        state = self.checkpoint()
        state['failed_delegations'][0][1]['resumable'] = False
        delegate = Mock()
        _, _, bodies = self.run_sequence([self.continuation(), self.result('partial', remaining=['verify'])],
                                         delegate=delegate, state=state)
        delegate.assert_not_called()
        self.assertIn('saved workspace is unavailable', json.dumps(bodies[-1]['messages']))

    def test_budget_blocker_returns_recoverable_partial(self):
        _, state, _ = self.run_sequence([self.result('partial', remaining=['Read back the artifact'])],
                                         state=self.checkpoint())
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'child_recovery_required')
        self.assertIn('a' * 16, ' '.join(state['outcome']['remaining_work']))

    def test_user_blocker_and_spent_recovery_remain_blocked(self):
        for reason, spent in [('permission_required', False), ('workflow_no_progress', False),
                              ('workflow_turn_limit', True)]:
            with self.subTest(reason=reason, spent=spent):
                state = self.checkpoint(reason)
                if spent:
                    state['child_recoveries'] = {'a' * 16: 1}
                _, state, _ = self.run_sequence([self.result('partial', remaining=['Read back'])], state=state)
                self.assertEqual(state['outcome']['status'], 'blocked')

    def test_successful_same_session_recovery_records_resolution(self):
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.continuation('b' * 40), self.result()],
                                         delegate=delegate, state=self.checkpoint())
        delegate.assert_called_once()
        self.assertEqual(state['failed_delegations'], [])
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})
        resolution = state['resolved_delegations'][0]
        self.assertEqual(resolution['session_id'], 'a' * 16)
        self.assertEqual(resolution['previous_reason'], 'workflow_turn_limit')
        self.assertEqual(resolution['revision'], 'b' * 40)
        self.assertEqual(resolution['evidence'], ['read-back verified'])

    def test_repeated_budget_failure_is_not_submitted_twice(self):
        delegate = Mock(return_value=json.dumps({'sessionId': 'a' * 16, 'role': 'qa_engineer',
            'state': 'TASK_STATE_COMPLETED', 'resumable': True, 'answer': 'Read-back still pending',
            'outcome': {'status': 'blocked', 'reason': 'workflow_turn_limit',
                        'evidence': ['artifact exists'], 'remaining_work': ['Read back'], 'errors': []}}))
        _, state, _ = self.run_sequence([self.continuation(), self.result('partial', remaining=['Read back'])],
                                         delegate=delegate, state=self.checkpoint())
        self.assertEqual(state['outcome']['status'], 'blocked')
        _, state, _ = self.run_sequence([self.continuation(), self.result('partial', remaining=['Read back'])],
                                         delegate=delegate, state=state)
        self.assertEqual(delegate.call_count, 1)
        self.assertEqual(state['child_recoveries'], {'a' * 16: 1})

    def test_recovery_crosses_checkpoint_without_losing_prior_evidence(self):
        _, state, _ = self.run_sequence([self.result('partial', remaining=['Read back'])], state=self.checkpoint())
        delegate = Mock(return_value=self.completed())
        _, state, _ = self.run_sequence([self.continuation('b' * 40), self.result()], delegate=delegate, state=state)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(len(state['resolved_delegations']), 1)


    def test_stale_revision_or_empty_evidence_cannot_resolve_failure(self):
        for revision, evidence in [('c' * 40, ['old revision checked']), ('b' * 40, [])]:
            with self.subTest(revision=revision, evidence=evidence):
                delegate = Mock(return_value=self.completed(revision, evidence))
                _, state, _ = self.run_sequence([
                    self.continuation('b' * 40), self.result('partial', remaining=['Verify current artifact'])],
                    delegate=delegate, state=self.checkpoint())
                self.assertTrue(state['failed_delegations'])
                self.assertEqual(state['failed_delegations'][0][1]['status'], 'failed')
                self.assertFalse(state.get('resolved_delegations'))

    def test_server_target_revision_is_required_even_without_model_revision_argument(self):
        delegate = Mock(return_value=self.completed('c' * 40))
        _, state, _ = self.run_sequence([self.continuation(), self.result('partial', remaining=['Verify current SHA'])],
            delegate=delegate, state=self.checkpoint(), run_context={'target_revision': 'b' * 40})
        self.assertTrue(state['failed_delegations'])
        self.assertFalse(state.get('resolved_delegations'))

    def test_successful_qa_does_not_clear_backend_failure(self):
        from popot_agents.work_evidence import child_resolution
        evidence = json.loads(self.completed())
        with self.assertRaisesRegex(RuntimeError, 'unresolved work'):
            child_resolution({'role': 'backend_engineer'}, evidence)
        delegate = Mock(return_value=self.completed())
        new_qa = self.continuation()
        arguments = json.loads(new_qa['tool_calls'][0]['function']['arguments'])
        arguments.pop('session_id')
        new_qa['tool_calls'][0]['function']['arguments'] = json.dumps(arguments)
        _, state, _ = self.run_sequence([new_qa, self.result('partial', remaining=['Read back'])],
                                         delegate=delegate, state=self.checkpoint(role='backend_engineer'))
        self.assertEqual(state['failed_delegations'][0][1]['role'], 'backend_engineer')

    def test_child_does_not_start_duplicate_verification_owned_by_parent(self):
        delegate = Mock(return_value=self.completed())
        _, _, bodies = self.run_sequence([self.continuation(), self.result()], delegate=delegate,
            role={'name': 'backend_engineer', 'tools': []},
            run_context={'verification_owner': 'b' * 16, 'session_id': 'c' * 16})
        delegate.assert_not_called()
        instructions = ' '.join(m['content'] for m in bodies[0]['messages'] if m['role'] == 'system')
        self.assertIn('verification owner', instructions.lower())



def test_outage_recovery_handles_legacy_or_malformed_receipts():
    from popot_agents.child_results import (
        ChildResults,
        _outage_receipts,
        child_recovery_allowed,
    )
    assert not _outage_receipts({})
    read = ChildRecoveryTests.tool_receipt('call', 'a')
    assert not _outage_receipts({'evidence': [None, read.replace('mcp__github__get_file_contents', 'await_tasks')]})
    failure = ChildRecoveryTests().outage_checkpoint()['failed_delegations'][0][1]
    failure['previous_recovery_receipts'] = [None]
    assert not child_recovery_allowed(failure, 1, 2)
    children = ChildResults({'completed_delegations': {'old': {'outcome': {'artifacts': None}}}})
    assert children.artifact_catalog() == []
