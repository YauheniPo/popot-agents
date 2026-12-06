"""Reviewer checkpoints must stop tool execution once no work remains."""
import json
import unittest
from unittest.mock import Mock

from tests import test_agent_reliability as helpers


def call(name, args):
    return {'id': name, 'function': {'name': name, 'arguments': json.dumps(args)}}


def checkpoint(pending=None):
    return call('review_checkpoint', {'covered_files': ['app.py'],
        'decisions': ['Rejected timeout candidate: test passes on base and head.'],
        'remaining_work': pending or []})


class ReviewProgressTests(unittest.TestCase):
    run_sequence = helpers.AgentReliabilityTests.run_sequence
    result = staticmethod(helpers.AgentReliabilityTests.result)
    role = {'name': 'code_reviewer', 'tools': ['calculate']}

    def test_scalar_decision_checkpoint_preserves_pending_work_and_input(self):
        from popot_agents.worker.review_progress import ReviewProgress
        args = {'covered_files': ['progress.py'], 'decisions': 'Rejected stale main alert',
                'remaining_work': ['Verify PR head']}
        progress = ReviewProgress()
        progress.record(args, timeout_seconds=10, call_id='checkpoint')
        self.assertEqual(progress.snapshot['decisions'], ['Rejected stale main alert'])
        self.assertEqual(progress.snapshot['remaining_work'], ['Verify PR head'])
        self.assertFalse(progress.finished)
        self.assertIsInstance(args['decisions'], str)

    def test_scalar_decision_compatibility_preserves_other_checkpoint_validation(self):
        from popot_agents.tools import ToolInputError
        from popot_agents.worker.review_progress import ReviewProgress
        for change in ({'decisions': ''}, {'decisions': ' '}, {'decisions': 'x' * 2001},
                       {'remaining_work': 'none'}, {'covered_files': 'progress.py'},
                       {'extra': []}):
            with self.subTest(change=change):
                progress = ReviewProgress()
                args = {'covered_files': ['progress.py'], 'decisions': 'One decision',
                        'remaining_work': ['Verify PR head'], **change}
                with self.assertRaises(ToolInputError):
                    progress.record(args, timeout_seconds=10, call_id='invalid')
                self.assertIsNone(progress.snapshot)
                self.assertFalse(progress.finished)

    def test_remaining_work_error_explains_which_correction_to_make(self):
        from popot_agents.tools import ToolInputError
        from popot_agents.worker.review_progress import MAX_ITEMS, ReviewProgress
        progress = ReviewProgress()
        valid = {'covered_files': [], 'decisions': [], 'remaining_work': ['Verify CI']}
        progress.record(valid, timeout_seconds=10, call_id='valid')
        for fields, reason in (({}, 'missing'), ({'remaining_work': 'private task'}, 'array'),
                               ({'remaining_work': ['task'] * (MAX_ITEMS + 1)}, 'too many')):
            with self.subTest(reason=reason), self.assertRaises(ToolInputError) as caught:
                progress.record({'covered_files': [], 'decisions': [], **fields},
                                timeout_seconds=10, call_id='invalid')
            message = str(caught.exception)
            self.assertIn(reason, message.lower())
            self.assertIn('"remaining_work": [', message)
            self.assertNotIn('private task', message)
            self.assertEqual(progress.snapshot, valid)

    def test_review_requests_include_evidence_and_rerun_policy(self):
        _, _, bodies = self.run_sequence([
            {'tool_calls': [checkpoint(['Compare test_parser failure against base'])]},
            self.result()], role=self.role)
        content = '\n'.join(m['content'] for m in bodies[0]['messages'] if isinstance(m.get('content'), str))
        for rule in ('test IDs and failure causes', 'same failure counts',
                     'saved output', 'changed source, environment or invocation',
                     'required check or an unresolved risk'):
            self.assertIn(rule, content)

    def test_checkpoint_deltas_preserve_coverage_and_decision_history(self):
        from popot_agents.worker.review_progress import ReviewProgress
        progress = ReviewProgress()
        first = {'covered_files': ['a.py'], 'decisions': ['Rejected A: test passed'],
                 'remaining_work': ['Inspect b.py']}
        progress.record(first, timeout_seconds=10, call_id='first')
        output = json.loads(progress.record({'covered_files': [' b.py ', 'a.py'],
            'decisions': ['Rejected A: test passed', 'Supersedes A: new failing test'],
            'remaining_work': []}, timeout_seconds=10, call_id='second'))
        self.assertEqual(output['reported_progress']['covered_files'], ['a.py', 'b.py'])
        self.assertEqual(output['reported_progress']['decisions'],
                         ['Rejected A: test passed', 'Supersedes A: new failing test'])
        self.assertEqual(output['reported_progress']['remaining_work'], [])
        self.assertEqual(first['covered_files'], ['a.py'])

    def test_next_work_request_focuses_on_latest_remaining_work(self):
        _, _, bodies = self.run_sequence([
            {'tool_calls': [checkpoint(['Inspect only the remaining parser branch'])]},
            {'tool_calls': [call('calculate', {'expression': '2+2'})]}, self.result()], role=self.role)
        for body in bodies[1:]:
            focus = body['messages'][-1]
            self.assertEqual(focus['role'], 'system')
            self.assertIn('Inspect only the remaining parser branch', focus['content'])
            self.assertIn('new evidence', focus['content'])
            self.assertIn('Rejected timeout candidate', focus['content'])

    def test_checkpoint_with_no_remaining_work_forces_tool_free_final(self):
        _, state, bodies = self.run_sequence([
            {'tool_calls': [checkpoint()]}, self.result()], role=self.role)
        self.assertEqual(bodies[-1].get('tool_choice'), 'none')
        self.assertNotIn('tools', bodies[-1])
        self.assertEqual(state['review_progress']['covered_files'], ['app.py'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_final_summary_keeps_failure_comparison_rule(self):
        _, _, bodies = self.run_sequence([
            {'tool_calls': [checkpoint()]}, self.result()], role=self.role)
        self.assertIn('test IDs and failure causes', bodies[-1]['messages'][0]['content'])

    def test_checkpoint_final_partial_does_not_claim_budget_exhaustion(self):
        answer, state, _ = self.run_sequence([
            {'tool_calls': [checkpoint()]}, self.result('partial', 'CI remains unverified.',
                remaining=['Verify CI'])], role=self.role)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'agent_reported')
        self.assertNotIn('budget exhausted', answer)

    def test_pending_work_keeps_tools_available_and_decisions_in_history(self):
        _, state, bodies = self.run_sequence([
            {'tool_calls': [checkpoint(['Verify the publication response'])]}, self.result()], role=self.role)
        self.assertIn('tools', bodies[-1])
        self.assertIn('Rejected timeout candidate', json.dumps(bodies[-1]['messages']))
        self.assertEqual(state['review_progress']['remaining_work'], ['Verify the publication response'])

    def test_six_work_rounds_require_checkpoint_before_more_work(self):
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        _, _, bodies = self.run_sequence([*[calc]*6, {'tool_calls': [checkpoint()]}, self.result()], role=self.role)
        self.assertEqual([s['function']['name'] for s in bodies[6]['tools']], ['review_checkpoint'])
        self.assertNotIn('tools', bodies[7])

    def test_same_batch_cannot_delegate_after_reporting_no_remaining_work(self):
        delegate = Mock(return_value='must not execute')
        _, _, bodies = self.run_sequence([{'tool_calls': [checkpoint(),
            call('delegate_task', {'role': 'qa_engineer', 'task': 'Look harder'})]}, self.result()],
            role=self.role, delegate=delegate)
        delegate.assert_not_called()
        self.assertNotIn('tools', bodies[-1])

    def test_checkpoint_only_round_rejects_work_even_if_checkpoint_reopens_tools(self):
        delegate = Mock(return_value='must not execute')
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        self.run_sequence([*[calc]*6, {'tool_calls': [checkpoint(['Run required test']),
            call('delegate_task', {'role': 'qa_engineer', 'task': 'Run test'})]}, self.result()],
            role=self.role, delegate=delegate)
        delegate.assert_not_called()

    def test_invalid_checkpoint_does_not_mark_review_finished(self):
        _, state, bodies = self.run_sequence([{'tool_calls': [call('review_checkpoint',
            {'covered_files': [], 'decisions': [], 'remaining_work': 'none'})]}, self.result()], role=self.role)
        self.assertIn('tools', bodies[-1])
        self.assertNotIn('review_progress', state)

    def test_correcting_one_checkpoint_field_does_not_block_repair_of_another(self):
        def invalid(call_id, **change):
            tool = call('review_checkpoint', {
                'covered_files': ['app.py'], 'decisions': [], 'remaining_work': ['Verify CI'], **change})
            return {'tool_calls': [{**tool, 'id': call_id}]}

        _, state, bodies = self.run_sequence([
            invalid('paths', covered_files='app.py'),
            invalid('pending', remaining_work=['']),
            {'tool_calls': [checkpoint(['Verify CI'])]}, self.result('partial', remaining=['Verify CI']),
        ], role=self.role)
        self.assertIn('covered_files', json.loads(bodies[1]['messages'][-1]['content'])['error'])
        self.assertIn('remaining_work[0]', json.loads(bodies[2]['messages'][-1]['content'])['error'])
        self.assertEqual(state['review_progress']['remaining_work'], ['Verify CI'])
        self.assertEqual(state['outcome']['reason'], 'agent_reported')

    def test_nonreview_role_has_no_checkpoint_tool(self):
        _, _, bodies = self.run_sequence([self.result()], role={'tools': ['calculate']})
        self.assertNotIn('review_checkpoint', json.dumps(bodies[0]['tools']))

    def test_partial_resume_preserves_decisions_but_allows_new_work(self):
        _, state, _ = self.run_sequence([
            {'tool_calls': [checkpoint(['Run integration tests'])]}, self.result('partial',
            remaining=['Run integration tests'])], role=self.role)
        _, state, bodies = self.run_sequence([self.result()], role=self.role, state=state)
        self.assertIn('tools', bodies[0])
        self.assertIn('Rejected timeout candidate', json.dumps(bodies[0]['messages']))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_invalid_checkpoint_keeps_required_checkpoint_round_active(self):
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        _, _, bodies = self.run_sequence([*[calc]*6,
            {'tool_calls': [call('review_checkpoint', {})]}, {'tool_calls': [checkpoint()]},
            self.result()], role=self.role)
        for body in bodies[6:8]:
            self.assertEqual([s['function']['name'] for s in body['tools']], ['review_checkpoint'])
        self.assertNotIn('tools', bodies[-1])
