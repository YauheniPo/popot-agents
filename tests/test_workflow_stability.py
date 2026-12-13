import json
import unittest

from popot_agents.orchestrator.workflow import WorkflowRun
from popot_agents.worker.delegation_policy import handoff_task
from tests.test_workflow import POLICY
from tests import test_agent_reliability as reliability


class WorkflowStabilityTests(unittest.TestCase):
    def test_push_after_pr_read_refreshes_head_and_checks_before_reporting(self):
        from unittest.mock import patch
        from popot_agents.work_evidence import observe_tool_result

        old, new = 'a' * 40, 'b' * 40
        name = 'mcp__github__pull_request_read'
        args = {'owner': 'example', 'repo': 'repo', 'pullNumber': 63}
        old_read = observe_tool_result(name, args, json.dumps({'head': {'sha': old}}), 'old')
        push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                                   'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> topic', 'publish')
        helper = reliability.AgentReliabilityTests()
        schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
            'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
        def read(server, tool, arguments, **kwargs):
            self.assertEqual(tool, 'pull_request_read')
            if arguments['method'] == 'get':
                return json.dumps({'head': {'sha': next(heads)}})
            self.assertEqual(arguments['method'], 'get_check_runs')
            return json.dumps({'total_count': 1, 'check_runs': [check]})

        for available, minimal, moved in ((False, False, False), (True, False, False),
                                          (True, True, False), (True, True, True)):
            latest = 'c' * 40 if moved else new
            heads = iter([new, latest])
            check = {'name': 'CI', 'conclusion': 'success'}
            if not minimal:
                check['head_sha'] = new
            with self.subTest(available=available, minimal=minimal, moved=moved), \
                 patch('popot_agents.worker.http_harness.mcp_client.discover_tools',
                       return_value={name: schema} if available else {}), \
                 patch('popot_agents.worker.http_harness.mcp_client.call_tool', side_effect=read) as remote:
                child = {'role': 'backend_engineer', 'session_id': 'child', 'status': 'blocked',
                         'error': 'Repository export failed', 'outcome': {'status': 'blocked', 'revision': old},
                         'observations': [{**push, 'sourceSessionId': 'child'}]}
                state = {'messages': [{'role': 'user', 'content': 'Verify the PR'}],
                         'outcome': {'status': 'partial'}, 'tool_evidence': [old_read],
                         'failed_delegations': [[['backend_engineer', 'implement'], child]]}
                _, state, _ = helper.run_sequence([helper.result('partial', remaining=['Verify review'])],
                    role={'name': 'planner', 'tools': [], 'mcpServers': {'github': {}}}, state=state,
                    run_context={'authorization': ['Verify https://github.com/example/repo/pull/63']})
                self.assertEqual(state['outcome'].get('revision'), latest if available else None)
                self.assertEqual(remote.call_count, (3 if minimal else 2) if available else 0)
                if available and not moved:
                    self.assertIn(f'head {latest}, check runs passed', ' '.join(state['outcome']['evidence']))
                else:
                    self.assertIn('check runs', ' '.join(state['outcome']['remaining_work']).lower())

    def test_failed_checks_for_published_head_cannot_be_reported_as_passed(self):
        from popot_agents.work_evidence import observe_tool_result

        sha = 'b' * 40
        name = 'mcp__github__pull_request_read'
        args = {'owner': 'example', 'repo': 'repo', 'pullNumber': 63}
        push = observe_tool_result('bash', {'command': 'git push origin HEAD:topic'},
                                   'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> topic', 'push')
        head = observe_tool_result(name, args, json.dumps({'head': {'sha': sha}}), 'head')
        checks = observe_tool_result(name, {**args, 'method': 'get_check_runs'}, json.dumps({
            'check_runs': [{'name': 'CI', 'conclusion': 'failure', 'head_sha': sha}]}), 'checks')
        helper = reliability.AgentReliabilityTests()
        for status in ('completed', 'partial'):
            state = {'messages': [{'role': 'user', 'content': 'Verify the PR'}],
                     'outcome': {'status': 'partial'}, 'tool_evidence': [push, head, checks]}
            result = json.loads(helper.result(status)['content'])
            result['verification_status'] = 'passed'
            _, state, _ = helper.run_sequence([{'content': json.dumps(result)}],
                role={'tools': []}, state=state,
                run_context={'authorization': ['Verify https://github.com/example/repo/pull/63']})
            outcome = state['outcome']
            self.assertEqual(outcome['revision'], sha)
            self.assertEqual(outcome['status'], 'partial')
            self.assertEqual(outcome['verification_status'], 'failed')
            self.assertIn('CI failures: CI', ' '.join(outcome['remaining_work']))

    def test_repository_io_after_clean_published_head_preserves_file_handoff(self):
        import hashlib
        from unittest.mock import patch
        from popot_agents.artifacts import ArtifactError
        from popot_agents.work_evidence import observe_tool_result

        helper = reliability.AgentReliabilityTests()
        sha = 'b' * 40
        note = {'name': 'qa.txt', 'content': 'QA', 'sha256': hashlib.sha256(b'QA').hexdigest()}
        for dirty, remote, edited in ((0, sha, False), (1, sha, False), (0, 'a' * 40, False), (0, sha, True)):
            with self.subTest(dirty=dirty, remote=remote, edited=edited), \
                 patch('popot_agents.worker.http_harness.export_artifacts',
                       side_effect=[ArtifactError('repository_io'), [note]]) as export:
                local = observe_tool_result('bash', {'command': 'git rev-parse HEAD && git status --porcelain | wc -l'},
                                            f'exit_code=0\n{sha}\n{dirty}', 'local')
                pr = observe_tool_result('mcp__github__pull_request_read',
                    {'owner': 'example', 'repo': 'repo', 'pullNumber': 63},
                    json.dumps({'head': {'sha': remote}}), 'read')
                history = [{'role': 'user', 'content': 'Verify the PR'},
                           {'role': 'assistant', 'tool_calls': [{'id': 'local', 'function': {
                               'name': 'bash', 'arguments': '{}'}}]},
                           {'role': 'tool', 'tool_call_id': 'local', 'content': sha}]
                if edited:
                    history += [{'role': 'assistant', 'tool_calls': [{'id': 'edit', 'function': {
                        'name': 'write_file', 'arguments': '{}'}}]},
                        {'role': 'tool', 'tool_call_id': 'edit', 'content': 'file written'}]
                _, state, _ = helper.run_sequence([helper.result('partial', remaining=['Verify review'])],
                    role={'_ax_role': 'backend_engineer', 'tools': ['bash'], 'permissions': {'shell': True}},
                    state={'messages': history, 'outcome': {'status': 'partial'}, 'tool_evidence': [local, pr]},
                    run_context={'authorization': ['Verify https://github.com/example/repo/pull/63']})
                outcome = state['outcome']
                if not dirty and remote == sha and not edited:
                    self.assertNotEqual(outcome['reason'], 'artifact_export_failed')
                    self.assertIn('Repository export', ' '.join(outcome['warnings']))
                    self.assertEqual(outcome['artifacts'], [note])
                    self.assertEqual(export.call_count, 2)
                    self.assertNotIn('repository_revision', export.call_args.kwargs)
                else:
                    self.assertEqual(outcome['reason'], 'artifact_export_failed')
                    self.assertEqual(export.call_count, 1)

    def test_large_checkpoint_preserves_next_action_and_failure_in_continuation(self):
        from popot_agents.runtime_config import RUNTIME
        limit = RUNTIME['limits']['message_chars']
        run = WorkflowRun(POLICY, 'Finish the PR')
        outcome = {'status': 'partial', 'reason': 'artifact_export_failed',
                   'evidence': ['older tool output ' * limit],
                   'remaining_work': ['Commit the reviewed files and rerun test_retry'],
                   'errors': ['Dirty tracked files'], 'revision': 'c' * 40}
        run.begin()
        run.record({'answer': 'partial', 'outcome': outcome}, {'messages': []})
        for compact in (False, True):
            message = run.continuation(compact=compact)
            self.assertIn(outcome['remaining_work'][0], message)
            self.assertIn(outcome['errors'][0], message)
            self.assertIn(outcome['revision'], message)
            self.assertLessEqual(len(message), limit)
            if compact:
                self.assertNotIn('older tool output', message)
        self.assertEqual(run.meta['outcome']['evidence'], outcome['evidence'])

    def test_repeated_no_progress_stop_preserves_a_single_recovery_instruction(self):
        run = WorkflowRun(POLICY, 'Finish the PR')
        report = run.stop({'answer': 'blocked'}, 'workflow_no_progress')
        again = run.stop(report, 'workflow_no_progress')
        self.assertEqual(again['outcome']['remaining_work'], report['outcome']['remaining_work'])

    def test_first_partial_with_new_evidence_is_not_no_progress(self):
        policy = {**POLICY, 'max_no_progress': 1, 'max_turns': 3}
        run = WorkflowRun(policy, 'finish verified artifact')
        result = {'answer': 'Artifact created', 'outcome': {'status': 'partial',
                  'evidence': ['artifact verified'], 'errors': [], 'remaining_work': ['final assessment']}}
        checkpoint = {'messages': [{'role': 'tool', 'content': 'exit_code=0\nartifact verified'}]}
        run.begin()
        self.assertIsNone(run.record(result, checkpoint))
        self.assertEqual(run.meta['no_progress'], 0)
        run.begin()
        self.assertEqual(run.record(result, checkpoint)['outcome']['reason'], 'workflow_no_progress')

    def test_pr_metadata_implementer_cannot_finish_without_observed_revision(self):
        helper = reliability.AgentReliabilityTests()
        answer, state, _ = helper.run_sequence([helper.result(answer='PR ready to merge')],
            state={'messages': [{'role': 'user', 'content':
                'Update the description of https://github.com/example/repo/pull/47'}],
                'outcome': {'status': 'partial'}},
            role={'name': 'backend_engineer', '_workflow_coordinator': True, 'tools': []},
            run_context={'session_id': 'a' * 16, 'verification_owner': 'b' * 16,
                'authorization': ['Update https://github.com/example/repo/pull/47 description']})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertEqual(state['outcome']['reason'], 'implementation_revision_missing')
        self.assertIn('read', ' '.join(state['outcome']['remaining_work']).lower())
        self.assertNotIn('PR ready to merge', answer)

    def test_rejected_completion_does_not_present_the_unaccepted_readiness_claim(self):
        helper = reliability.AgentReliabilityTests()
        children = {'a' * 16: {'sessionId': 'a' * 16, 'role': 'backend_engineer',
            'outcome': {'status': 'completed', 'evidence': ['PR body updated']}}}
        answer, state, _ = helper.run_sequence([helper.result(answer='PR ready to merge')],
            state={'messages': [{'role': 'user', 'content':
                'Prepare https://github.com/example/repo/pull/47'}],
                'outcome': {'status': 'partial'}, 'completed_delegations': children},
            role={'name': 'planner', '_workflow_coordinator': True, 'tools': []},
            run_context={'authorization': ['Prepare https://github.com/example/repo/pull/47']})
        self.assertEqual(state['outcome']['status'], 'partial')
        self.assertNotIn('PR ready to merge', answer)
        self.assertIn(state['outcome']['reason'], answer)
        recovery = ' '.join(state['outcome']['remaining_work']).lower()
        self.assertIn('read-only', recovery)
        self.assertIn('do not repeat', recovery)

    def test_pr_metadata_result_reuses_an_actual_revision_read(self):
        helper = reliability.AgentReliabilityTests()
        revision = 'e' * 40
        for declared in (None, revision, 'f' * 40):
            with self.subTest(declared=declared):
                report = helper.result()
                if declared:
                    content = json.loads(report['content'])
                    report['content'] = json.dumps({**content, 'revision': declared})
                _, state, _ = helper.run_sequence([report], state={
                    'messages': [{'role': 'user', 'content':
                        'Update https://github.com/example/repo/pull/47 description'}],
                    'outcome': {'status': 'partial'},
                    'tool_evidence': [{'kind': 'revision', 'source': 'tool_result',
                        'status': 'observed', 'revision': revision, 'revisionSource': 'pr_head',
                        'repository': 'example/repo', 'pullRequest': 47}]},
                    role={'name': 'backend_engineer', '_workflow_coordinator': True, 'tools': []},
                    run_context={'session_id': 'a' * 16, 'verification_owner': 'b' * 16,
                        'authorization': ['Update https://github.com/example/repo/pull/47 description']})
                self.assertEqual(state['outcome']['status'], 'partial' if declared == 'f' * 40 else 'completed')
                if declared != 'f' * 40:
                    self.assertEqual(state['outcome']['revision'], revision)

    def test_metadata_child_recovers_with_one_head_read_and_existing_qa_is_reused(self):
        from unittest.mock import patch
        from tests.test_harness_loops import tool_call
        helper = reliability.AgentReliabilityTests()
        revision = 'e' * 40
        authority = 'Finalize https://github.com/example/repo/pull/47 without repeating writes'
        context = {'session_id': 'd' * 16, 'verification_owner': '0' * 16,
                   'authorization': [authority]}
        role = {'name': 'backend_engineer', '_workflow_coordinator': True, 'tools': ['bash']}
        _, state, _ = helper.run_sequence([helper.result()], role=role, run_context=context)
        self.assertEqual(state['outcome']['status'], 'partial')
        with patch('popot_agents.worker.http_harness.execute_tool',
                   return_value='exit_code=0\n' + revision + '\n') as execute:
            _, recovered, _ = helper.run_sequence([
                {'tool_calls': [tool_call('head-read', 'bash', {'command': 'git rev-parse HEAD'})]},
                helper.result()], state=state, role=role, run_context=context)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(recovered['outcome']['status'], 'completed')
        self.assertEqual(recovered['outcome']['revision'], revision)
        children = {sid * 16: {'sessionId': sid * 16, 'role': name,
            'outcome': {'status': 'completed', 'revision': revision, 'evidence': ['verified'],
                        'verification_status': 'passed'}}
            for sid, name in [('a', 'backend_engineer'), ('b', 'code_reviewer'), ('c', 'qa_engineer')]}
        children['d' * 16] = {'sessionId': 'd' * 16, 'role': 'backend_engineer',
                             'reportedAt': '2026-11-08T11:03:04Z', 'outcome': recovered['outcome']}
        _, accepted, bodies = helper.run_sequence([helper.result()], state={
            'messages': [{'role': 'user', 'content': authority}], 'outcome': {'status': 'partial'},
            'completed_delegations': children},
            role={'name': 'planner', '_workflow_coordinator': True, 'tools': []},
            run_context={'authorization': [authority]})
        self.assertEqual(accepted['outcome']['status'], 'completed')
        self.assertEqual(accepted['outcome']['revision'], revision)
        self.assertEqual(len(bodies), 1)

    def test_resume_interruption_retains_safe_state_diagnostic(self):
        from popot_agents.orchestrator.main import AgentResumeError
        from tests import test_workflow as workflows
        failure = AgentResumeError('private transport detail')
        failure.diagnostic = {'task': 'popot-chat-' + 'a' * 16,
            'phase': 'Failed', 'reason': 'ActorSuspendFailed', 'operation': 'confirm_suspension',
            'probe': 'AX ssh timed out',
            'private': 'must not be persisted'}
        _, response, _ = workflows.WorkflowTests().run_workflow([failure], allow_error=True)
        diagnostic = response['outcome']['failure']['diagnostic']
        self.assertEqual(diagnostic['reason'], 'ActorSuspendFailed')
        self.assertEqual(diagnostic['operation'], 'confirm_suspension')
        self.assertEqual(diagnostic['probe'], 'AX ssh timed out')
        self.assertNotIn('private', diagnostic)
        self.assertNotIn('private transport detail', str(response))

    def test_root_ssh_interruption_retains_the_redacted_error_tail(self):
        import os
        import subprocess
        from unittest.mock import patch
        from ax_local.api.ax_runner import AxCommandError
        from tests import test_workflow as workflows
        secret = 'fixture-root-transport-secret'
        with patch.dict(os.environ, {'MODEL_API_KEY': secret}):
            failure = AxCommandError('ssh', subprocess.CompletedProcess([], 1, '',
                'x' * 3000 + '\nconnection reset; token=' + secret))
            _, response, _ = workflows.WorkflowTests().run_workflow([failure], allow_error=True)
        diagnostic = response['outcome']['failure']['diagnostic']
        self.assertEqual(diagnostic['exit_code'], 1)
        self.assertIn('connection reset', diagnostic['stderr'])
        self.assertLessEqual(len(diagnostic['stderr']), 2000)
        self.assertNotIn(secret, json.dumps(response))
        self.assertEqual(response['outcome']['reason'], 'workflow_execution_uncertain')

    def test_planner_accepts_attributed_child_pr_readback_without_own_git_tools(self):
        helper = reliability.AgentReliabilityTests()
        revision = 'e' * 40
        children = {'a' * 16: {'sessionId': 'a' * 16, 'role': 'backend_engineer',
            'reportedAt': '2026-11-05T22:11:00Z',
            'outcome': {'status': 'completed', 'evidence': ['PR body updated']}}}
        for sid, role in [('b' * 16, 'code_reviewer'), ('c' * 16, 'qa_engineer')]:
            children[sid] = {'sessionId': sid, 'role': role, 'outcome': {
                'status': 'completed', 'revision': revision, 'evidence': ['verified']},
                'observations': [{'kind': 'revision', 'revision': revision, 'status': 'observed',
                    'sourceSessionId': sid, 'revisionSource': 'pr_head',
                    'repository': 'yauhenipo/popot-agents', 'pullRequest': 46,
                    'observedAt': '2026-11-05T22:19:00Z'}]}
        for invalid in (None, 'wrong_pr', 'wrong_repository', 'stale', 'wrong_session', 'failed_child', 'unobserved'):
            with self.subTest(invalid=invalid):
                data = json.loads(json.dumps(children))
                for child in list(data.values())[1:]:
                    observation = child['observations'][0]
                    if invalid == 'wrong_pr': observation['pullRequest'] = 47
                    if invalid == 'wrong_repository': observation['repository'] = 'other/repo'
                    if invalid == 'stale': observation['observedAt'] = '2026-11-05T22:10:00Z'
                    if invalid == 'wrong_session': observation['sourceSessionId'] = 'd' * 16
                    if invalid == 'failed_child': child['outcome']['status'] = 'failed'
                    if invalid == 'unobserved': child.pop('observations')
                state = {'messages': [{'role': 'user', 'content':
                    'Review https://github.com/YauheniPo/popot-agents/pull/46'}],
                    'outcome': {'status': 'partial'}, 'completed_delegations': data}
                _, state, _ = helper.run_sequence([helper.result()], state=state,
                    run_context={'authorization': [state['messages'][0]['content']]},
                    role={'name': 'planner', '_workflow_coordinator': True, 'tools': []})
                self.assertEqual(state['outcome']['status'], 'partial' if invalid else 'completed')
                if not invalid: self.assertEqual(state['outcome']['revision'], revision)

    def test_continuation_reports_remaining_workflow_budget(self):
        run = WorkflowRun(POLICY, 'finish the task')
        run.begin()
        run.record({'answer':'more work','outcome':{'status':'partial','evidence':['checked'],
            'errors':[],'remaining_work':['publish']}}, {'messages':[]})
        continuation = run.continuation()
        self.assertIn('3 coordinator turns remain', continuation)
        self.assertRegex(continuation, r'\d+ seconds remain')

    def test_optional_prior_answer_cannot_displace_authorization(self):
        from popot_agents.runtime_config import RUNTIME
        limit = RUNTIME['limits']['message_chars']
        authority = 'Do not push. ' + 'x' * (limit - 2500)
        text = handoff_task('Review the requested revision', [
            {'role':'user','content':authority}, {'role':'assistant','content':'old claim '*2000}], {})
        self.assertIn(authority, text)
        self.assertLessEqual(len(text), limit)

    def test_optional_delegation_evidence_cannot_displace_authorization(self):
        from popot_agents.runtime_config import RUNTIME
        limit = RUNTIME['limits']['message_chars']
        authority = 'Do not push. ' + 'x' * (limit - 2500)
        assignment = 'Verify the requested revision'
        text = handoff_task(assignment, [{'role': 'user', 'content': authority}], {},
                            previous_attempt={'answer': 'Prior result ' * limit},
                            checks=[{'summary': 'Unusually large check result ' * limit}])
        self.assertIn(authority, text)
        self.assertIn(assignment, text)
        self.assertNotIn('Previous attempt', text)
        self.assertNotIn('Matching tool-observed checks', text)
        self.assertLessEqual(len(text), limit)

    def test_failed_tool_calls_do_not_count_as_progress(self):
        run = WorkflowRun(POLICY, 'fix')
        result = {'answer':'still blocked','outcome':{'status':'partial','evidence':[],
            'errors':['same input error'],'remaining_work':['correct input']}}
        for count in (1,2,3):
            run.begin()
            terminal = run.record(result, {'messages':[{'role':'tool','tool_call_id':str(i),
                'content':json.dumps({'isError':True,'error':'same input error'})} for i in range(count)]})
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_different_failed_checks_are_new_diagnostic_observations(self):
        run = WorkflowRun(POLICY, 'fix')
        checkpoint = {'messages': []}
        for failure in ('FAILED test_a: wrong default', 'FAILED test_b: wrong parsing'):
            checkpoint['messages'].append({'role': 'tool', 'tool_call_id': failure,
                                          'content': 'exit_code=1\n' + failure})
            run.begin()
            self.assertIsNone(run.record({'answer': failure, 'outcome': {'status': 'partial',
                'evidence': [failure], 'errors': [], 'remaining_work': ['fix failed check']}}, checkpoint))

    def test_repeated_failed_check_with_new_call_id_is_not_progress(self):
        run = WorkflowRun(POLICY, 'fix')
        checkpoint = {'messages': []}
        for call_id in ('first', 'retry', 'retry-again'):
            checkpoint['messages'].append({'role': 'tool', 'tool_call_id': call_id,
                                          'content': 'exit_code=1\nFAILED test_a: wrong default'})
            run.begin()
            terminal = run.record({'answer': call_id, 'outcome': {'status': 'partial',
                'evidence': [call_id], 'errors': [], 'remaining_work': ['fix failed check']}}, checkpoint)
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_no_progress_explains_how_to_reconcile_a_child_checkpoint(self):
        run = WorkflowRun(POLICY, 'finish PR work')
        result = {'answer': 'No new result', 'outcome': {'status': 'partial',
            'evidence': ['commit was pushed'], 'errors': [],
            'remaining_work': ['verify review threads']}}
        for _ in range(3):
            run.begin()
            terminal = run.record(result, {'messages': []})
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')
        self.assertIn('verify review threads', terminal['outcome']['remaining_work'])
        self.assertTrue(any('reconcile' in item.lower() and 'same session' in item.lower()
                            for item in terminal['outcome']['remaining_work']))

    def test_rephrasing_partial_without_new_receipts_is_not_progress(self):
        run = WorkflowRun(POLICY, 'fix and verify PR')
        checkpoint = {'messages': [{'role': 'tool', 'tool_call_id': 'review',
                                   'content': 'F1 requires an implementation fix'}]}
        for phrasing in ('Fix F1 and run QA', 'QA and the F1 correction remain', 'Finish QA and fix F1'):
            run.begin()
            terminal = run.record({'answer': phrasing, 'outcome': {'status': 'partial',
                'evidence': [phrasing], 'errors': [], 'remaining_work': [phrasing]}}, checkpoint)
        self.assertEqual(terminal['outcome']['reason'], 'workflow_no_progress')

    def test_new_authorization_allows_reconciliation_of_unchanged_receipts(self):
        run = WorkflowRun(POLICY, 'fix and verify PR')
        checkpoint = {'messages': [{'role': 'tool', 'tool_call_id': 'review',
                                   'content': 'F1 requires an implementation fix'}]}
        result = {'answer': 'pending', 'outcome': {'status': 'partial', 'evidence': ['F1'],
                  'errors': [], 'remaining_work': ['fix F1']}}
        run.begin()
        self.assertIsNone(run.record(result, checkpoint))
        run.meta['authorization'].append('Only deliver the review; do not change code')
        run.begin()
        self.assertIsNone(run.record(result, checkpoint))

    def test_new_child_report_counts_as_progress_without_new_tool_messages(self):
        run = WorkflowRun(POLICY, 'fix and verify PR')
        checkpoint = {'messages': [{'role': 'tool', 'content': 'delegated review'}]}
        result = {'answer': 'pending', 'outcome': {'status': 'partial', 'evidence': ['F1'],
                  'errors': [], 'remaining_work': ['fix F1']}}
        run.begin()
        self.assertIsNone(run.record(result, checkpoint))
        checkpoint['completed_delegations'] = {'a' * 16: {'role': 'code_reviewer',
            'outcome': {'status': 'completed', 'verification_status': 'failed', 'evidence': ['F1']}}}
        run.begin()
        self.assertIsNone(run.record(result, checkpoint))

    def test_text_only_task_can_make_progress_without_tools(self):
        run = WorkflowRun(POLICY, 'write a proposal')
        for evidence in ('Scope drafted', 'Alternatives compared'):
            run.begin()
            self.assertIsNone(run.record({'answer': evidence, 'outcome': {'status': 'partial',
                'evidence': [evidence], 'errors': [], 'remaining_work': ['finish proposal']}}, {'messages': []}))

    def test_independent_runs_have_stable_distinct_identifiers(self):
        first = WorkflowRun(POLICY, 'one')
        second = WorkflowRun(POLICY, 'two')
        self.assertNotEqual(first.meta['run_id'], second.meta['run_id'])
        self.assertEqual(first.meta['run_id'], WorkflowRun(POLICY, '', first.meta).meta['run_id'])

    def test_old_review_cannot_accept_new_implementation_revision(self):
        helper = reliability.AgentReliabilityTests()
        children = {}
        for sid,role,revision in [('a','backend_engineer','2'),('b','code_reviewer','1'),('c','qa_engineer','1')]:
            children[sid*16]={'sessionId':sid*16,'role':role,'answer':'verified',
                'outcome':{'status':'completed','revision':revision*40,
                    'evidence':['verified current source'],'errors':[],'remaining_work':[]}}
        state={'messages':[{'role':'user','content':'Fix https://github.com/example/repo/pull/1'}],
            'outcome':{'status':'partial'},'completed_delegations':children}
        _,state,_=helper.run_sequence([helper.result()],state=state,
            role={'_workflow_coordinator':True,'tools':[]})
        self.assertEqual(state['outcome']['status'],'partial')
        self.assertIn('revision', ' '.join(state['outcome']['remaining_work']).lower())

    def test_matching_revision_is_accepted_and_stale_checkout_does_not_replace_pr_head(self):
        from popot_agents.worker.verification import acceptance_revision, verified_roles, observed_revision
        children=[{'role':r,'reportedAt':'2026-11-01T09:00:00Z','outcome':{
            'status':'completed','revision':'2'*40,'evidence':['verified']}}
            for r in ('backend_engineer','code_reviewer','qa_engineer')]
        receipts=[{'revision':'1'*40,'kind':'checks','status':'passed','observedAt':'2026-11-01T10:00:00Z'}]
        self.assertEqual(acceptance_revision(children,receipts),'2'*40)
        self.assertEqual(verified_roles(children,'2'*40),{'backend_engineer','code_reviewer','qa_engineer'})
        receipts.append({'revision':'3'*40,'revisionSource':'pr_head','status':'observed',
                         'observedAt':'2026-11-01T11:00:00Z'})
        self.assertEqual(acceptance_revision(children,receipts),'3'*40)
        self.assertEqual(verified_roles(children,'3'*40),set())
        self.assertIsNone(observed_revision({'revision':'4'*40},receipts))
        self.assertIsNone(observed_revision({},[{'revision':'4'*40,'status':'failed'}]))

    def test_run_history_is_bounded_and_keeps_terminal_reason(self):
        from popot_agents.orchestrator.workflow import run_history
        previous={'run_id':'prior','state':'blocked','turns':4,'outcome':{'reason':'workflow_turn_limit'}}
        saved={'sessionId':'a'*16,'roleConfig':{'_workflow':previous,
               '_workflow_runs':[{'run_id':str(i),'state':'completed'} for i in range(25)]}}
        history=run_history(saved,WorkflowRun(POLICY,'follow-up'))
        self.assertEqual(len(history),20)
        self.assertEqual(history[-1]['reason'],'workflow_turn_limit')
        self.assertEqual(history[-1]['run_id'],'prior')

    def test_native_handoff_uses_server_scope_without_automatic_continuations(self):
        from unittest.mock import Mock
        helper=reliability.AgentReliabilityTests()
        delegate=Mock(return_value=json.dumps({'sessionId':'a'*16,'role':'qa_engineer',
            'state':'TASK_STATE_COMPLETED','answer':'verified',
            'outcome':{'status':'completed','evidence':['verified'],'errors':[],'remaining_work':[]}}))
        helper.run_sequence([helper.delegate_call(),helper.result()],delegate=delegate,
            state={'messages':[{'role':'user','content':'old handoff wrapper'}],'outcome':{'status':'partial'}},
            run_context={'authorization':['Original task: do not push. Coordinator turn is a literal user phrase.'],
                         'assignments':['Review the existing change only.'],'can_delegate':True})
        task=delegate.call_args.args[0]['task']
        self.assertIn('do not push',task)
        self.assertIn('Coordinator turn is a literal user phrase',task)
        self.assertIn('Review the existing change only',task)
        self.assertIn(json.dumps({'role': 'assigning_agent', 'content': 'Review the existing change only.'}), task)
        self.assertNotIn(json.dumps({'role': 'user', 'content': 'Review the existing change only.'}), task)
        self.assertNotIn('old handoff wrapper',task)

    def test_partial_implementation_exports_local_commit_when_pr_head_is_still_old(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import subprocess
        from unittest.mock import patch
        from popot_agents.repository_handoff import bundle_from_artifacts
        from popot_agents.work_evidence import observe_tool_result
        from popot_agents import tools

        with TemporaryDirectory() as directory, patch.object(tools, 'WORKSPACE_ROOT', Path(directory)):
            repo = Path(directory) / 'source'
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()
            git('init', '-q')
            for message in ('Public head', 'Local fix'):
                git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '--allow-empty', '-qm', message)
            head, local = git('rev-parse', 'HEAD^'), git('rev-parse', 'HEAD')
            receipts = [
                observe_tool_result('bash', {'command': 'git rev-parse HEAD'}, 'exit_code=0\n' + local, 'checkout'),
                observe_tool_result('mcp__github__pull_request_read', {'owner': 'example', 'repo': 'repo',
                    'pullNumber': 47}, json.dumps({'head': {'sha': head}}), 'pr')]
            state = {'messages': [{'role': 'user', 'content': 'Prepare local work for review'}],
                     'outcome': {'status': 'partial'}, 'tool_evidence': receipts}
            helper = reliability.AgentReliabilityTests()
            def checkpoint(report):
                _, result, _ = helper.run_sequence([report],
                    state=dict(state), role={'_ax_role': 'backend_engineer', 'tools': ['bash'],
                                            'permissions': {'shell': True}},
                    run_context={'authorization': ['Prepare https://github.com/example/repo/pull/47']})
                return result['outcome']

            partial = helper.result('partial', remaining=['Verify the local fix'])
            with patch('popot_agents.worker.http_harness.export_artifacts', return_value=[]) as export:
                self.assertEqual(checkpoint(partial)['revision'], head)
                completed = checkpoint(helper.result())
                self.assertEqual(completed['status'], 'completed')
                self.assertEqual(completed['revision'], head)
                self.assertEqual(export.call_args.kwargs['repository_revision'], head)
                self.assertTrue(export.call_args.kwargs['repository_published'])
            outcome = checkpoint(partial)
            self.assertEqual(outcome['status'], 'partial')
            self.assertEqual(outcome['revision'], local)
            self.assertEqual(bundle_from_artifacts(outcome['artifacts'], local)['revision'], local)

            damaged = [{**artifact, 'sha256': '0' * 64} for artifact in outcome['artifacts']]
            with patch('popot_agents.worker.http_harness.export_artifacts', return_value=damaged):
                rejected = checkpoint(partial)
            self.assertEqual(rejected['reason'], 'artifact_export_failed')
            self.assertEqual(rejected['status'], 'partial')
            self.assertEqual(rejected['revision'], head)
            self.assertIn('Repository handoff', ' '.join(rejected['errors']))

    def test_acceptance_uses_the_newest_pr_head_for_the_requested_pull_request(self):
        from popot_agents.worker.verification import acceptance_revision, requested_pull_request
        children=[{'role':'backend_engineer','reportedAt':'2026-11-01T09:00:00Z','outcome':{
            'status':'completed','revision':'2'*40,'evidence':['verified']}}]
        target=requested_pull_request([{'role':'user','content':
            'Review https://github.com/YauheniPo/popot-agents/pull/37 and fix it'}])
        self.assertEqual(target,{'repository':'yauhenipo/popot-agents','pullRequest':37})
        own={'revision':'3'*40,'revisionSource':'pr_head','status':'observed',
             'observedAt':'2026-11-01T10:00:00Z','repository':'yauhenipo/popot-agents','pullRequest':37}
        newer={'revision':'4'*40,'revisionSource':'pr_head','status':'observed',
               'observedAt':'2026-11-01T11:00:00Z','repository':'yauhenipo/popot-agents','pullRequest':37}
        other={'revision':'5'*40,'revisionSource':'pr_head','status':'observed',
               'observedAt':'2026-11-01T12:00:00Z','repository':'yauhenipo/popot-agents','pullRequest':38}
        unbound={'revision':'6'*40,'revisionSource':'pr_head','status':'observed',
                 'observedAt':'2026-11-01T13:00:00Z'}
        self.assertEqual(acceptance_revision(children,[newer,own],target),'4'*40)
        self.assertEqual(acceptance_revision(children,[own,newer],target),'4'*40)
        self.assertEqual(acceptance_revision(children,[own,other,unbound],target),'3'*40)
        self.assertEqual(acceptance_revision(children,[own],None),'3'*40)

    def test_ambiguous_pull_request_links_never_bind_acceptance(self):
        from popot_agents.worker.verification import AMBIGUOUS, acceptance_revision, requested_pull_request
        children=[{'role':'backend_engineer','reportedAt':'2026-11-01T09:00:00Z','outcome':{
            'status':'completed','revision':'2'*40,'evidence':['verified']}}]
        target=requested_pull_request([{'role':'user','content':
            'Compare https://github.com/YauheniPo/popot-agents/pull/37 with '
            'https://github.com/YauheniPo/popot-agents/pull/38'}])
        self.assertIs(target,AMBIGUOUS)
        foreign={'revision':'5'*40,'revisionSource':'pr_head','status':'observed',
                 'observedAt':'2026-11-01T12:00:00Z','repository':'other/repo','pullRequest':9}
        unbound={'revision':'6'*40,'revisionSource':'pr_head','status':'observed',
                 'observedAt':'2026-11-01T13:00:00Z'}
        self.assertEqual(acceptance_revision(children,[foreign,unbound],target),'2'*40)
        self.assertEqual(acceptance_revision(children,[unbound]),'6'*40)


def test_combined_test_and_push_receipt_is_scoped_and_failed_readback_degrades_claimed_pass():
    from unittest.mock import patch
    from tests.test_harness_loops import tool_call

    helper = reliability.AgentReliabilityTests()
    url = 'https://github.com/example/repo/pull/42'
    name = 'mcp__github__pull_request_read'
    schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    state = {'messages': [{'role': 'user', 'content': url}], 'outcome': {'status': 'partial'}}
    report = json.loads(helper.result()['content'])
    report['verification_status'] = 'passed'
    output = 'exit_code=0\n1 passed\n   aaaaaaa..bbbbbbb  HEAD -> feature\n'
    with patch('popot_agents.worker.http_harness.execute_tool', return_value=output), \
         patch('popot_agents.worker.http_harness.mcp_client.discover_tools', return_value={name: schema}), \
         patch('popot_agents.worker.http_harness.mcp_client.call_tool', side_effect=RuntimeError('unavailable')) as read:
        _, state, _ = helper.run_sequence([
            {'tool_calls': [tool_call('publish', 'bash', {'command': 'python -m pytest -q && git push origin HEAD:feature'})]},
            {'tool_calls': [tool_call('calculation', 'calculate', {'expression': '1 + 1'})]},
            {'content': json.dumps(report)}], state=state,
            role={'tools': ['bash', 'calculate'], 'permissions': {'shell': True}, 'mcpServers': {'github': {}}},
            run_context={'authorization': [url]})
    read.assert_called_once()
    publication = next(receipt for receipt in state['tool_evidence'] if receipt['kind'] == 'publication')
    assert publication['repository'] == 'example/repo'
    assert publication['pullRequest'] == 42
    assert state['outcome']['reason'] == 'publication_readback_missing'
    assert 'verification_status' not in state['outcome']


def test_unscoped_git_push_is_preserved_without_starting_pr_refresh():
    from unittest.mock import patch
    from tests.test_harness_loops import tool_call

    helper = reliability.AgentReliabilityTests()
    state = {'outcome': {'status': 'partial'}}
    with patch('popot_agents.worker.http_harness.execute_tool',
               return_value='exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> feature\n'):
        _, state, _ = helper.run_sequence([
            {'tool_calls': [tool_call('publish', 'bash', {'command': 'git push origin HEAD:feature'})]},
            helper.result()], state=state, role={'tools': ['bash'], 'permissions': {'shell': True}})
    publication = next(receipt for receipt in state['tool_evidence'] if receipt['kind'] == 'publication')
    assert 'repository' not in publication
    assert 'pullRequest' not in publication


def test_pr_readback_stops_without_a_head_or_time_for_the_query():
    from unittest.mock import patch
    from popot_agents.work_evidence import observe_tool_result

    helper = reliability.AgentReliabilityTests()
    url = 'https://github.com/example/repo/pull/42'
    name = 'mcp__github__pull_request_read'
    schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    push = observe_tool_result('bash', {'command': 'git push origin HEAD:feature'},
                               'exit_code=0\n   aaaaaaa..bbbbbbb  HEAD -> feature', 'push')
    for budget_exhausted in (False, True):
        state = {'messages': [{'role': 'user', 'content': url}],
                 'outcome': {'status': 'partial'}, 'tool_evidence': [push]}
        clock = [0.0]
        def discover(*_args, **_kwargs):
            if budget_exhausted:
                clock[0] = 60.0
            return {name: schema}
        with patch('popot_agents.worker.http_harness.mcp_client.discover_tools', side_effect=discover), \
             patch('popot_agents.worker.http_harness.mcp_client.call_tool', return_value='{}') as read:
            model = [] if budget_exhausted else [helper.result('partial', remaining=['Recheck the head'])]
            _, state, bodies = helper.run_sequence(model, state=state, timeout=60, clock=clock,
                role={'tools': [], 'mcpServers': {'github': {}}}, run_context={'authorization': [url]})
        assert state['outcome']['status'] == 'partial'
        if budget_exhausted:
            read.assert_not_called()
            assert bodies == []
        else:
            read.assert_called_once()
            assert read.call_args.args[2]['method'] == 'get'
            assert 'revision' not in state['outcome']


def test_recovered_qa_must_match_fresh_pr_head():
    from popot_agents.worker.verification import acceptance_revision, verified_roles

    old, new = 'a' * 40, 'b' * 40
    saved = [{'role': role, 'reportedAt': '2026-12-01T10:00:00Z',
              'outcome': {'status': 'completed', 'revision': old, 'findings': [], 'evidence': ['tests passed']}}
             for role in ('backend_engineer', 'qa_engineer')]
    target = {'repository': 'example/project', 'pullRequest': 90}
    observation = {**target, 'observedAt': '2026-12-01T11:00:00Z', 'revision': new,
                   'revisionSource': 'pr_head', 'status': 'observed'}
    assert 'qa_engineer' in verified_roles(saved, old, require_findings=True)
    revision = acceptance_revision(saved, [observation], target)
    assert revision == new
    assert 'qa_engineer' not in verified_roles(saved, revision, require_findings=True)


def test_recovery_refuses_push_when_fresh_pr_read_fails():
    from unittest.mock import patch
    from tests.test_harness_loops import tool_call

    helper = reliability.AgentReliabilityTests()
    url = 'https://github.com/example/repo/pull/42'
    name = 'mcp__github__pull_request_read'
    schema = {'server': 'github', 'native_name': 'pull_request_read', 'schema': {
        'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}}
    with patch('popot_agents.worker.http_harness.execute_tool', return_value='exit_code=0') as execute, \
         patch('popot_agents.worker.http_harness.mcp_client.discover_tools', return_value={name: schema}), \
         patch('popot_agents.worker.http_harness.mcp_client.call_tool', side_effect=RuntimeError('offline')) as read:
        helper.run_sequence([
            {'tool_calls': [tool_call('publish', 'bash', {'command': 'git push origin HEAD:feature'})]},
            helper.result('blocked', remaining=['check PR'])],
            role={'tools': ['bash'], 'permissions': {'shell': True}, 'mcpServers': {'github': {}}},
            run_context={'authorization': [url], 'resumed_from': 'a' * 32, 'run_id': 'b' * 32})
    execute.assert_not_called()
    read.assert_called_once()
