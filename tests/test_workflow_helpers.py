"""Branch coverage for the workflow outcome, receipt and continuation helpers."""
import json
import unittest
from types import SimpleNamespace

from popot_agents.orchestrator.workflow import (
    _outcome_rejection,
    _pending_child_reports,
    _progress_material,
    _tool_message_receipt,
    _turn_prefix,
)


class OutcomeRejectionTests(unittest.TestCase):
    """An outcome is recordable only with the documented evidence contract."""

    def test_missing_outcome_is_rejected(self):
        self.assertEqual(_outcome_rejection(None), 'workflow_missing_outcome')

    def test_non_string_evidence_is_invalid(self):
        outcome = {'status': 'partial', 'evidence': 'checked',
                   'remaining_work': [], 'errors': []}
        self.assertEqual(_outcome_rejection(outcome), 'workflow_invalid_outcome')

    def test_partial_outcome_with_evidence_is_recordable(self):
        outcome = {'status': 'partial', 'evidence': ['checked'],
                   'remaining_work': ['publish'], 'errors': []}
        self.assertIsNone(_outcome_rejection(outcome))

    def test_completed_outcome_needs_evidence(self):
        outcome = {'status': 'completed', 'evidence': [' '],
                   'remaining_work': [], 'errors': []}
        self.assertEqual(_outcome_rejection(outcome), 'workflow_unverified_completion')

    def test_completed_outcome_rejects_unfinished_work(self):
        outcome = {'status': 'completed', 'evidence': ['checked'],
                   'remaining_work': ['publish'], 'errors': []}
        self.assertEqual(_outcome_rejection(outcome), 'workflow_unverified_completion')

    def test_completed_outcome_with_evidence_is_recordable(self):
        outcome = {'status': 'completed', 'evidence': ['checked'],
                   'remaining_work': [], 'errors': []}
        self.assertIsNone(_outcome_rejection(outcome))


class ToolMessageReceiptTests(unittest.TestCase):
    """Tool messages count as work only when they carry an observed result."""

    def test_pending_message_proves_no_work(self):
        item = {'role': 'tool', 'content': json.dumps({'pending': True})}
        self.assertIsNone(_tool_message_receipt(item))

    def test_failure_digest_distinguishes_a_failed_command(self):
        kind, digest = _tool_message_receipt({'content': 'exit_code=1\nboom\n'})
        self.assertEqual(kind, 'failure')
        self.assertEqual(len(digest), 64)

    def test_successful_command_is_a_receipt(self):
        kind, _ = _tool_message_receipt({'tool_call_id': 'c1', 'content': 'exit_code=0\nok\n'})
        self.assertEqual(kind, 'receipt')

    def test_shell_archive_name_is_ignored_only_when_full_output_is_visible(self):
        def receipt(name, content, archive_id, offset=0):
            path = '.tool-results/' + archive_id * 32 + '.txt'
            trailer = f'\nFull output: {path}\nRead with read_tool_output path={path} offset={offset} limit=48000.'
            return _tool_message_receipt({'content': content + trailer}, {'name': name})

        for status in (0, 1):
            content = f'exit_code={status}\nsource'
            self.assertEqual(receipt('bash', content, 'a'), receipt('bash', content, 'b'))
            self.assertNotEqual(receipt('bash', content, 'a'), receipt('bash', content + ' changed', 'a'))
        self.assertNotEqual(receipt('bash', content, 'a', 48000), receipt('bash', content, 'b', 48000))
        self.assertNotEqual(receipt('read_file', content, 'a'), receipt('read_file', content, 'b'))

    def test_plain_message_is_a_receipt(self):
        kind, _ = _tool_message_receipt({'tool_call_id': 'c2', 'content': 'plain output'})
        self.assertEqual(kind, 'receipt')


class PRProgressTests(unittest.TestCase):
    def test_pr_diagnosis_counts_new_evidence_instead_of_new_child_ids(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        from tests.test_workflow import POLICY, result

        workflow = WorkflowRun({**POLICY, 'max_turns': 10}, 'Diagnose the failing integration')
        messages, completed = [], {}
        for i, path in enumerate(('setup', 'api', 'db', 'db', 'db')):
            messages.extend([{'role': 'assistant', 'tool_calls': [{'id': str(i), 'function': {
                'name': 'read_file', 'arguments': json.dumps({'path': path})}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': path + ' diagnostics'}])
            completed[str(i)] = {'sessionId': str(i), 'role': 'qa_engineer',
                                 'outcome': {'status': 'completed', 'evidence': ['same check']}}
            workflow.begin()
            terminal = workflow.record(result('partial', remaining=['Inspect logs']),
                {'pr_repair': True, 'messages': messages, 'completed_delegations': completed})
            if i < 4:
                self.assertIsNone(terminal)
            if i == 3:
                self.assertIn('unchanged', workflow.continuation(compact=True))
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_pr_repair_advances_on_new_shell_file_reads_but_not_archive_paths_or_timestamps(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        from tests.test_workflow import POLICY, result
        workflow = WorkflowRun({**POLICY, 'max_turns': 10}, 'Investigate the checks')
        messages = []
        for i, path in enumerate(('setup', 'api', 'db', 'db', 'db')):
            archive = f'.tool-results/{i:032x}.txt'
            for command, output in [('cat ' + path, path + ' diagnostics'), ('date', str(i))]:
                call_id = command + str(i)
                messages.extend([{'role': 'assistant', 'tool_calls': [{'id': call_id, 'function': {
                    'name': 'bash', 'arguments': json.dumps({'command': command})}}]},
                    {'role': 'tool', 'tool_call_id': call_id, 'content':
                        f'exit_code=0\n{output}\nFull output: {archive}\nRead with read_tool_output path={archive} offset=0 limit=8000.'}])
            workflow.begin()
            terminal = workflow.record(result('partial', remaining=['Inspect logs']),
                {'pr_repair': True, 'messages': messages, 'pr_tree': 'same'})
            if i < 4:
                self.assertIsNone(terminal)
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_pr_repair_stops_on_repeated_reads_but_advances_on_changes(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        from tests.test_workflow import POLICY, result
        workflow = WorkflowRun({**POLICY, 'max_turns': 10},
                               'Prepare this PR for green CI https://github.com/example/repo/pull/90')
        workflow.meta['pr_requirements'] = {'repair': True, 'repository': 'example/repo', 'pullRequest': 90}
        outcome = result('partial', remaining=['fix checks'])
        for index, tree in enumerate(('before', 'before', 'edited', 'edited', 'edited')):
            workflow.begin()
            checkpoint = {'messages': [{'role': 'tool', 'content': f'poll timestamp {index}'}],
                          'tool_evidence': [], 'pr_tree': tree}
            terminal = workflow.record(outcome, checkpoint)
            if index < 4:
                self.assertIsNone(terminal)
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')


class ProgressMaterialTests(unittest.TestCase):
    """A rewritten summary cannot replace observed tool work."""

    def test_changing_wait_receipts_and_clock_values_cannot_extend_a_stalled_task(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        from tests.test_workflow import POLICY, result

        for tool in ('delegate_task', 'delegate_plan', 'await_tasks', 'utc_time'):
            with self.subTest(tool=tool):
                workflow = WorkflowRun({**POLICY, 'max_turns': 5, 'max_no_progress': 2}, 'Compare reports')
                for i in range(3):
                    value = f'10:00:0{i}Z' if tool == 'utc_time' else json.dumps({'sessionId': f'{i:016x}'})
                    messages = [{'role': 'assistant', 'tool_calls': [{'id': str(i), 'function': {
                                    'name': tool, 'arguments': '{}'}}]},
                                {'role': 'tool', 'tool_call_id': str(i), 'content': value}]
                    workflow.begin()
                    stop = workflow.record(result('partial', remaining=['Review reports']), {'messages': messages})
                    if i < 2:
                        self.assertIsNone(stop)
                self.assertEqual(stop['outcome']['reason'], 'workflow_no_progress')

    def test_pending_tool_messages_are_skipped(self):
        checkpoint = {'messages': [
            {'role': 'tool', 'content': json.dumps({'pending': True})},
            {'role': 'assistant', 'content': 'summary'},
        ]}
        outcome = {'evidence': ['checked'], 'remaining_work': [], 'errors': []}
        material = _progress_material(checkpoint, outcome, 'authorized task')
        self.assertEqual(material['tool_receipts'], [])
        self.assertEqual(material['authorization'], 'authorized task')

    def test_archiving_an_unchanged_tool_response_is_not_workflow_progress(self):
        from popot_agents.worker.context import compact_tool_results

        outcome = {'evidence': [], 'remaining_work': ['check PR'], 'errors': []}
        for output in ('a' * 4000, 'exit_code=1\n' + 'b' * 4000):
            messages = [{'role': 'assistant', 'tool_calls': [{'id': 'a', 'function': {
                'name': 'bash', 'arguments': '{"command":"git status"}'}}]},
                {'role': 'tool', 'tool_call_id': 'a', 'content': output}]
            before = _progress_material({'messages': messages}, outcome, [])
            compact_tool_results(messages, lambda _: 'archive-id', budget_chars=2000, recent_results=0)
            self.assertNotEqual(messages[-1]['content'], output)
            self.assertEqual(_progress_material({'messages': messages}, outcome, []), before)

    def test_saved_progress_metadata_stays_out_of_resumed_provider_requests(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        helper = AgentReliabilityTests()
        state = {'messages': [{'role': 'system', 'content': 'Check results'},
            {'role': 'user', 'content': 'Read source'},
            {'role': 'assistant', 'tool_calls': [{'id': 'a', 'function': {
                'name': 'read_file', 'arguments': '{"path":"source.py"}'}}]},
            {'role': 'tool', 'tool_call_id': 'a', 'content': 'archived output',
             '_ax_progress_receipt': ['receipt', 'd' * 64]}], 'outcome': {'status': 'partial'}}
        _, _, bodies = helper.run_sequence([helper.result()], state=state)
        message = next(m for m in bodies[0]['messages'] if m.get('tool_call_id') == 'a')
        self.assertEqual(message['content'], 'archived output')
        self.assertNotIn('_ax_progress_receipt', message)

    def test_completed_delegations_replace_text_material(self):
        checkpoint = {'completed_delegations': {'s1': {'role': 'backend_engineer'}}}
        outcome = {'evidence': ['checked'], 'remaining_work': [], 'errors': []}
        material = _progress_material(checkpoint, outcome, 'authorized task')
        self.assertEqual(len(material['completed_delegations']), 1)
        self.assertNotIn('evidence', material)
        self.assertEqual(material['authorization'], 'authorized task')
        self.assertEqual(material['tool_receipts'], [])
        self.assertEqual(material['failed_observations'], [])


class PendingChildTests(unittest.TestCase):
    """Only a pending child report keeps the workflow run alive."""

    def test_pending_child_report(self):
        checkpoint = {'failed_delegations': [['backend_engineer', {'pending': True}]]}
        self.assertTrue(_pending_child_reports(checkpoint))

    def test_checkpoint_without_delegations(self):
        self.assertFalse(_pending_child_reports({}))


class TurnPrefixTests(unittest.TestCase):
    """The continuation prompt names the turn it resumes."""

    def test_next_turn_prefix(self):
        workflow = SimpleNamespace(meta={'turns': 2})
        self.assertIn('begin turn 3', _turn_prefix(workflow))

    def test_verification_prefix(self):
        workflow = SimpleNamespace(meta={'turns': 3, 'awaiting_children': True,
                                         'verificationPhaseStarted': True})
        self.assertIn('for verification', _turn_prefix(workflow))

    def test_child_wait_prefix(self):
        workflow = SimpleNamespace(meta={'turns': 4, 'awaiting_children': True})
        self.assertIn('Child wait finished', _turn_prefix(workflow))


def test_repeated_failed_suite_with_different_timings_cannot_renew_repair_budget():
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.work_evidence import pr_progress_keys
    from tests.test_workflow import POLICY, result

    workflow = WorkflowRun({**POLICY, 'max_turns': 10}, 'Repair the failing suite')
    report = result('partial', remaining=['Fix the failing test'])
    report['outcome']['reason'] = 'work_budget_exhausted'
    keys = set()
    for i, count in enumerate([4, 2, 2, 2]):
        receipt = {'kind': 'checks', 'status': 'failed', 'source': 'tool_result',
                   'revision': 'a' * 40, 'commandSha256': 'b' * 64, 'exitCode': 1,
                   'summary': f'{count} failed, 6 passed in 12{i}.33s (0:02:0{i})'}
        keys.update(pr_progress_keys([receipt]))
        workflow.begin()
        terminal = workflow.record(report, {'messages': [], 'pr_tree': 'unchanged',
            'pr_repair': True, 'tool_evidence': [receipt], 'pr_observations': sorted(keys)})
        if i < 3:
            assert terminal is None
    assert terminal
    assert terminal['outcome']['reason'] == 'workflow_no_progress'


def test_different_suites_with_identical_counts_advance_the_repair():
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.work_evidence import observe_tool_result
    from tests.test_workflow import POLICY, result

    workflow = WorkflowRun({**POLICY, 'max_turns': 10}, 'Verify all three suites')
    for suite in ('auth', 'billing', 'reports'):
        output = json.dumps({'exit_code': 0, 'dirty': 0, 'dirty_after': 0,
            'revision': 'a' * 40, 'revision_after': 'a' * 40, 'summary': '10 passed in 1.33s'})
        receipt = observe_tool_result('run_checks', {'command': ['pytest', f'tests/test_{suite}.py']},
                                      output, suite)
        workflow.begin()
        assert workflow.record(result('partial', remaining=['Inspect uncovered code']),
            {'messages': [], 'pr_repair': True, 'pr_tree': 'same', 'tool_evidence': [receipt]}) is None
        assert workflow.meta['no_progress'] == 0


def test_empty_check_command_does_not_mask_a_real_suite_with_the_same_summary():
    from popot_agents.work_evidence import observe_tool_result, pr_progress_keys

    output = json.dumps({'exit_code': 0, 'summary': '10 passed in 1.33s'})
    receipts = [observe_tool_result('run_checks', {'command': command}, output, str(i))
                for i, command in enumerate(([], [], ['pytest', 'tests/test_auth.py']))]
    assert len(pr_progress_keys(receipts[:2])) == 1
    assert len(pr_progress_keys(receipts)) == 2


def test_repeated_passing_suite_on_same_tree_does_not_renew_repair_budget():
    from popot_agents.orchestrator.workflow import WorkflowRun
    from popot_agents.work_evidence import observe_tool_result, pr_progress_keys
    from tests.test_workflow import POLICY, result

    workflow = WorkflowRun(POLICY, 'Improve patch coverage')
    report = result('partial', remaining=['Add tests'])
    report['outcome']['reason'] = 'work_budget_exhausted'
    keys = set()
    commands = set()
    for i, flags in enumerate(([], ['--branch'], ['--parallel-mode'])):
        argv = ['python', '-m', 'coverage', 'run', *flags, '-m', 'pytest', '-q']
        output = json.dumps({'exit_code': 0, 'dirty': 0, 'dirty_after': 0,
            'revision': 'a' * 40, 'revision_after': 'a' * 40,
            'summary': f'2392 passed, 57 skipped, 1 warning, 1329 subtests passed in 16{i}.77s (0:02:4{i})'})
        receipt = observe_tool_result('run_checks', {'command': argv}, output, str(i))
        assert receipt['status'] == 'passed'
        commands.add(receipt['commandSha256'])
        keys.update(pr_progress_keys([receipt]))
        workflow.begin()
        terminal = workflow.record(report, {'messages': [], 'pr_tree': 'unchanged',
            'pr_repair': True, 'tool_evidence': [receipt], 'pr_observations': sorted(keys)})
        if i < 2:
            assert terminal is None
            prompt = workflow.continuation(compact=True)
            assert 'work_budget_exhausted' in prompt
            assert f'unchanged turns: {i}/' in prompt
            assert 'Avoid repeating the baseline' not in prompt
            assert 'Add tests' in prompt
    assert len(commands) == 3
    assert terminal
    assert terminal['outcome']['reason'] == 'workflow_no_progress'


def test_pr_progress_distinguishes_changed_results_and_unsummarized_commands():
    from popot_agents.work_evidence import pr_progress_keys

    check = {'source': 'tool_result', 'kind': 'checks', 'status': 'passed',
             'commandSha256': 'a' * 64, 'summary': 'ℹ pass 52'}
    original = pr_progress_keys([check])
    assert original == pr_progress_keys([{**check, 'commandSha256': 'b' * 64}])
    for change in ({'summary': 'ℹ pass 53'}, {'status': 'failed'}, {'revision': 'b' * 40}):
        assert original != pr_progress_keys([{**check, **change}])
    generic = {**check, 'summary': 'Check completed'}
    assert pr_progress_keys([generic]) != pr_progress_keys([{**generic, 'commandSha256': 'b' * 64}])
