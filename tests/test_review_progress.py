"""Reviewer checkpoints preserve progress independently of the final report."""
import json
import unittest

import pytest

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
        self.assertIsInstance(args['decisions'], str)

    def test_scalar_decision_compatibility_preserves_other_checkpoint_validation(self):
        from popot_agents.tools import ToolInputError
        from popot_agents.worker.review_progress import ReviewProgress
        for change in ({'decisions': ''}, {'decisions': ' '}, {'decisions': 'x' * 2001},
                       {'remaining_work': 'none'}, {'covered_files': 'progress.py'},
                       {'covered_files': '["progress.py", 3]'},
                       {'covered_files': '["progress.py"]\n"not an array"'},
                       {'extra': []}):
            with self.subTest(change=change):
                progress = ReviewProgress()
                args = {'covered_files': ['progress.py'], 'decisions': 'One decision',
                        'remaining_work': ['Verify PR head'], **change}
                with self.assertRaises(ToolInputError):
                    progress.record(args, timeout_seconds=10, call_id='invalid')
                self.assertIsNone(progress.snapshot)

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

    def test_reviewer_reads_failure_comparison_and_rerun_guidance_on_demand(self):
        from tests.test_async_delegation import call as request
        guide = {'name': 'engineering/ax-workflow', 'path': 'verification.md'}
        _, _, bodies = self.run_sequence([request('read_skill', guide), self.result()],
            role={**self.role, 'skills': [guide['name']]})
        initial = json.dumps(bodies[0]['messages'])
        response = next(m['content'] for m in bodies[1]['messages'] if m.get('tool_call_id') == 'call')
        for rule in ('test IDs and failure causes', 'saved output', 'changed source, environment or invocation'):
            self.assertNotIn(rule, initial)
            self.assertIn(rule, response)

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

    def test_visible_checkpoint_is_not_repeated_in_system_instructions(self):
        _, _, bodies = self.run_sequence([
            {'tool_calls': [checkpoint(['Inspect only the remaining parser branch'])]},
            {'tool_calls': [call('calculate', {'expression': '2+2'})]}, self.result()], role=self.role)
        for body in bodies[1:]:
            notes = [m for m in body['messages'] if 'Rejected timeout candidate' in (m.get('content') or '')
                     and m['role'] != 'assistant']
            self.assertEqual([m['role'] for m in notes], ['tool'])
            self.assertIn('Inspect only the remaining parser branch', notes[0]['content'])

    def test_reviewer_can_finish_voluntarily_after_empty_checkpoint(self):
        _, state, bodies = self.run_sequence([
            {'tool_calls': [checkpoint()]}, self.result()], role=self.role)
        self.assertIn('tools', bodies[-1])
        self.assertEqual(state['review_progress']['covered_files'], ['app.py'])
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_checkpoint_does_not_verify_the_assigned_revision(self):
        _, state, _ = self.run_sequence([{'tool_calls': [checkpoint()]}, self.result()], role=self.role,
                                         run_context={'target_revision': 'a' * 40})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'verification_revision_missing')

    def test_string_encoded_covered_files_allow_review_to_continue(self):
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        for covered_files in ('["app.py", "tests/test_api.py"]', '["app.py"]\n["tests/test_api.py"]'):
            with self.subTest(covered_files=covered_files):
                encoded = {'covered_files': covered_files, 'decisions': ['Compare only the current head'],
                           'remaining_work': ['Verify CI']}
                report = {'tool_calls': [call('review_checkpoint', encoded)]}
                _, state, bodies = self.run_sequence([*[calc] * 6, report, calc,
                    self.result('partial', remaining=['Verify CI'])], role=self.role)
                self.assertIn('calculate', [schema['function']['name'] for schema in bodies[7]['tools']])
                self.assertEqual(state['review_progress']['covered_files'], ['app.py', 'tests/test_api.py'])
                self.assertEqual(state['review_progress']['remaining_work'], ['Verify CI'])

    def test_resume_restores_notes_when_tool_output_is_no_longer_visible(self):
        snapshot = {'covered_files': ['app.py'], 'decisions': ['Check cause on base'],
                    'remaining_work': ['Verify CI']}
        state = {'messages': [{'role': 'user', 'content': 'Review code'}],
                 'review_progress': snapshot, 'outcome': {'status': 'partial'}}
        _, saved, bodies = self.run_sequence([self.result()], role=self.role, state=state)
        restored = bodies[0]['messages'][-1]
        self.assertEqual(restored['role'], 'user')
        self.assertEqual(json.loads(restored['content']), {'unverified_review_checkpoint': snapshot})
        self.assertNotIn(restored, saved['messages'])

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

    def test_reviewer_controls_when_to_checkpoint_without_periodic_instructions(self):
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        _, state, bodies = self.run_sequence([*[calc] * 13, self.result()], role=self.role)
        for body in bodies:
            self.assertEqual({schema['function']['name'] for schema in body['tools']},
                             {'calculate', 'review_checkpoint'})
            self.assertNotIn('tool_choice', body)
            for message in body['messages']:
                if message['role'] == 'system':
                    self.assertNotIn('checkpoint', message['content'].lower())
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_reviewer_can_follow_new_evidence_in_same_or_next_batch(self):
        for same_batch in (True, False):
            with self.subTest(same_batch=same_batch):
                check = call('calculate', {'expression': '27+15'})
                batches = [[checkpoint(), check]] if same_batch else [[checkpoint()], [check]]
                _, state, bodies = self.run_sequence([
                    *({'tool_calls': batch} for batch in batches), self.result()], role=self.role)
                output = next(m['content'] for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'calculate')
                self.assertIn('42', output)
                self.assertEqual(state['outcome']['status'], 'completed')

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

    def test_resume_replaces_saved_mandatory_checkpoint_instructions(self):
        old_instruction = ('Use review_checkpoint to keep covered files, accepted/rejected candidates with reasons, '
                           'and concrete remaining work explicit.\n'
                           'Every six work rounds the runtime requests only this checkpoint.')
        state = {'messages': [{'role': 'system', 'content': old_instruction},
                              {'role': 'user', 'content': 'Review the original revision'}],
                 'outcome': {'status': 'partial'}}
        _, _, bodies = self.run_sequence([self.result()], role=self.role, state=state)
        instructions = [message['content'] for message in bodies[0]['messages'] if message['role'] == 'system']
        self.assertNotIn(old_instruction, instructions)
        schema = next(tool['function'] for tool in bodies[0]['tools']
                      if tool['function']['name'] == 'review_checkpoint')
        self.assertIn('Optional review notes', schema['description'])

    def test_repeated_invalid_optional_checkpoints_preserve_progress_and_allow_work(self):
        calc = {'tool_calls': [call('calculate', {'expression': '2+2'})]}
        invalid = call('review_checkpoint', {'covered_files': {}})
        next_check = {**call('calculate', {'expression': '3+4'}), 'id': 'check-after-rejection'}
        _, state, bodies = self.run_sequence([
            {'tool_calls': [checkpoint(['Verify CI'])]}, *[calc] * 6,
            {'tool_calls': [{**invalid, 'id': 'first-rejection'}]},
            {'tool_calls': [{**invalid, 'id': 'second-rejection'}]}, {'tool_calls': [next_check]},
            self.result('partial', remaining=['Verify CI'])], role=self.role)
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['review_progress']['remaining_work'], ['Verify CI'])
        outputs = {message['tool_call_id']: message['content'] for message in bodies[-1]['messages']
                   if message['role'] == 'tool'}
        self.assertEqual(json.loads(outputs['second-rejection'])['code'], 'invalid_review_checkpoint')
        self.assertEqual(outputs['check-after-rejection'], '7')


def test_string_encoded_covered_files_are_rejected_when_blank_or_over_the_item_cap():
    from popot_agents.tools import ToolInputError
    from popot_agents.worker.review_progress import MAX_ITEMS, ReviewProgress

    oversized = json.dumps([f'file{index}.py' for index in range(MAX_ITEMS + 1)])
    # Decoding stops at the cap, so trailing text after an oversized array is never parsed.
    for covered_files, reason in (('   ', 'must be an array'), (oversized + ' trailing text', 'too many items')):
        with pytest.raises(ToolInputError, match=reason):
            ReviewProgress().record({'covered_files': covered_files, 'decisions': [], 'remaining_work': []},
                                    timeout_seconds=10, call_id='checkpoint')
