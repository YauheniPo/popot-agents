import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from popot_agents.worker.turn_memory import (
    TurnMemory, _project_paths, parse_summary, project_dataset, scrub,
)
from popot_agents.worker.pi_session import run_session
from popot_agents.runtime_config import MEMORY, RUNTIME

ROLE = {'mcpServers': {'cognee': {'command': ['python', 'memory.py'],
                                 'tools': ['remember', 'recall', 'memory_status']}}}
ENV = {'HARNESS_BASE_URL': 'http://model/v1', 'HARNESS_MODEL': 'example',
       'HARNESS_TURN_TIMEOUT_SECONDS': '60', 'COGNEE_PASSWORD': 'private-password',
       'HARNESS_TOOL_ENV_NAMES_JSON': '["COGNEE_PASSWORD"]'}
TASK = 'Review https://github.com/Owner/Repo/pull/68'


class TurnMemoryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('popot_agents.worker.pi_session.model_contract',
                                return_value={'pr_requirements': None, 'artifact_requirements': {}}))

    def test_resume_replaces_broken_checkpoint_memory_before_sending(self):
        from popot_agents.prompts import render_prompt
        client = Mock()
        client.recall.return_value = [{'text': 'new evidence'}]
        old = render_prompt('memory/context') + '\n["broken old record'
        state = {'messages': [{'role': 'user', 'content': old}, {'role': 'user', 'content': TASK}],
                 'outcome': {'status': 'blocked'}}
        bodies = []
        def respond(call, **kwargs):
            bodies.append(json.loads(call.data))
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps({
                'answer': 'OK', 'status': 'completed', 'evidence': [], 'errors': [],
                'remaining_work': [], 'memories': []})}}]}).encode())
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            run_session(TASK, ROLE, state=state)
        messages = [m['content'] for m in bodies[0]['messages']]
        self.assertNotIn(old, messages)
        self.assertTrue(any('new evidence' in m for m in messages))

    def test_planner_gets_bounded_pr_context_only_once_per_turn(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call
        client = Mock()
        client.recall.return_value = [{'text': 'prior guide ' + str(i) + 'x' * 1200} for i in range(8)]
        helper = AgentReliabilityTests()
        with patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}):
            _, _, bodies = helper.run_sequence([call('calculate', {'expression':'2+2'}), helper.result(),
                {'content':'{"memories":[]}'}], role={**ROLE, '_ax_role':'planner', 'tools':['calculate']},
                env=ENV, run_context={'authorization':[TASK], 'pr_requirements':{
                    'repository':'owner/repo', 'pullRequest':68, 'repair':True, 'coverage_scope':'patch',
                    'minimum_coverage':100, 'issues':True}})
        self.assertEqual(client.recall.call_args.kwargs['top_k'], 2)
        self.assertEqual(str(bodies[0]['messages']).count('prior guide'), 2)
        self.assertNotIn('prior guide', str(bodies[1]['messages']))
        self.assertEqual(client.memory_progress.call_args.args[1]['inspection']['with_memory'], 1)

    def test_pinned_work_only_recalls_checks_for_the_same_clean_revision(self):
        client = Mock()
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
        memory.observe('tests', 'run_checks', {}, json.dumps({'exit_code': 0, 'summary': '5 passed',
            'revision': 'a'*40, 'revision_after': 'a'*40, 'dirty': 0, 'dirty_after': 0}))
        memory.save({'memories': [{'kind':'check', 'text':'5 passed', 'source':'tests', 'quote':'5 passed'}]})
        record = json.loads(client.remember.call_args.args[0])
        client.recall.return_value = [{'text':'5 passed','raw':{'external_metadata':{'popot_memory':{'record':record}}}},
                                      {'text':'Keep stable order'}]
        self.assertIn('5 passed', memory.context(60, revision='a'*40))
        other = memory.context(60, revision='b'*40)
        self.assertNotIn('5 passed', other)
        self.assertIn('Keep stable order', other)
        self.assertEqual(memory.progress['inspection']['results'][0]['decision'], 'revision_mismatch')

    def test_conflicts_and_old_check_results_are_flagged_without_deletion(self):
        client = Mock()
        record = {'recorded_at': '2024-01-01T10:00:00Z', 'memories': [{'kind':'check'}]}
        client.recall.return_value = [
            {'text': 'CACHE_SIZE=10', 'raw': {'external_metadata': {'popot_memory': {'record': record}}}},
            {'text': 'CACHE_SIZE=20'}, {'text': 'CACHE_SIZE_OTHER=30'}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            self.assertEqual(len(json.loads(memory.context(60).split('\n', 1)[1])), 3)
        first, second, unrelated = memory.progress['inspection']['results']
        self.assertEqual(len(first['warnings']), 2)
        self.assertIn('CACHE_SIZE', second['warnings'][0])
        self.assertFalse(unrelated.get('warnings'))

    def test_inspector_links_ranked_results_to_model_request_without_credentials(self):
        client = Mock()
        chunk_id = 'e56ad283-43aa-42cd-92b5-5848e308597f'
        item = {'text': 'Review private-password', 'score': 0.41, 'raw': {'id': chunk_id}}
        client.recall.return_value = [item, item, {'text': 'x' * 4100}]
        calls = []
        def respond(call, **kwargs):
            calls.append(call)
            reply = 'OK' if len(calls) == 1 else '{"memories":[]}'
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': reply}}]}).encode())
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'OK')
        info = client.memory_progress.call_args.args[1]['inspection']
        self.assertEqual(info['query'], TASK)
        self.assertEqual([r['decision'] for r in info['results']], ['selected', 'duplicate', 'record_limit'])
        self.assertEqual(info['results'][0]['id'], chunk_id)
        self.assertNotIn('private-password', str(info))
        self.assertEqual(info['requests'][0]['id'], calls[0].get_header('X-popot-request-id'))
        self.assertTrue(info['requests'][0]['included'])
        self.assertEqual(info['requests'][0]['response'], 'OK')

    def test_shell_without_memory_password(self):
        from popot_agents.tools import execute_tool
        from popot_agents.worker import mcp_client
        with patch.dict(os.environ, ENV):
            git_env = mcp_client._parameters({'command': ['python', '-m', 'mcp_server_git']}).env
            self.assertFalse('COGNEE_PASSWORD' in git_env or 'COGNEE_API_URL' in git_env)
            adapter = str(Path(mcp_client.__file__).with_name('cognee_memory.py'))
            self.assertTrue(mcp_client._parameters({'command': ['python', adapter]}).env.get('COGNEE_PASSWORD'))
            self.assertIn('exit_code=0', execute_tool('bash', {'command': 'test -z "$COGNEE_PASSWORD"'}, ['bash']))
            self.assertTrue(TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock()).enabled)

    def test_memory_scope_switch_stops_capture(self):
        from popot_agents.worker.pi_session import PiSession
        with patch.dict(os.environ, ENV, clear=True):
            session = PiSession.__new__(PiSession)
            session.memory = TurnMemory(ROLE, [{'role': 'user', 'content': '[project: alpha]'}], client=Mock())
            session.__dict__.update(messages=[], user_context=[], user_updates={}, checkout=None,
                included_intervention_ids=set(), infer_contract=lambda: (None, {}), recall_context='old')
            with patch('popot_agents.worker.pi_session._pending_interventions',
                       return_value=[{'id': 'id', 'message': '[project: beta]'}]):
                session.include_interventions()
            self.assertFalse(session.memory.enabled)
            self.assertFalse(session.recall_context)
            self.assertEqual(session.memory.datasets_for('recall'), [])
            self.assertEqual(session.memory.datasets_for('code_dependencies'), [])

    def test_only_primary_evidence_can_establish_facts(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        memory.observe('child', 'await_tasks', {}, '{"answer":"all pass"}')
        memory.observe('tests', 'run_checks', {}, '{"exit_code":1,"summary":"1 passed, 1 failed"}')
        self.assertEqual(memory.tools[-1]['status'], 'error')
        self.assertEqual(memory.save({'memories': [
            dict(kind='check', source='tests', quote='1 passed', text='Everything passed'),
            dict(kind='fact', source='child', quote='all pass', text='Verified by child')]}), 0)

    def test_recall_counts_only_selected_chunks(self):
        with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, chunk_chars=20):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
            memory.client.recall.return_value = [{'text': 'A' * 30}]
            self.assertEqual(memory.context(60), '')
            self.assertEqual(memory.tools[-1]['chunks'], 0)
            self.assertEqual(memory.progress['chunks'], 0)

    def test_recall_packs_only_complete_ranked_records_inside_both_limits(self):
        client = Mock()
        client.recall.return_value = [
            {'text': 'A' * 26}, {'text': 'B' * 41}, {'text': 'C' * 32},
            {'text': 'D' * 6}, {'text': 'A' * 26}]
        with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, chunk_chars=40, context_chars=50):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            body = memory.context(60).split('\n', 1)[1]
        self.assertLessEqual(len(body), 50)
        self.assertEqual(json.loads(body), ['A' * 26, 'D' * 6])

    def test_memory_progress_separates_recall_proposal_and_acknowledgement(self):
        client = Mock()
        client.recall.return_value = [{'text': 'private history'}]
        client.remember.return_value = {'status': 'running'}
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            memory.context(60)
            memory.observe('call', 'bash', {}, 'evidence only')
            memory.save({'memories': [{'kind': 'fix', 'source': 'call', 'quote': 'evidence only',
                                      'text': 'Use the shared cache.'}]}, task_status='completed')
        events = [c.args[1] for c in client.memory_progress.call_args_list]
        self.assertEqual([e['read'] for e in events[:2]], ['requesting', 'retrieved'])
        self.assertEqual(events[1]['chunks'], 1)
        self.assertEqual([e['write'] for e in events[-2:]], ['saving', 'accepted'])
        self.assertEqual(events[-1]['notes'], [{'kind': 'fix', 'text': 'Use the shared cache.'}])
        self.assertNotIn('private history', str(events))
        self.assertNotIn('evidence only', str(events))

    def test_memory_progress_timeout_does_not_prevent_recall(self):
        client = Mock()
        client.memory_progress.side_effect = TimeoutError()
        client.recall.return_value = [{'text': 'prior note'}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            self.assertIn('prior note', memory.context(60))
        self.assertTrue(client.memory_progress.called)

    def test_short_turn_bounds_both_memory_session_events(self):
        client = Mock()
        timeouts = []
        client.session_event.side_effect = lambda _event: timeouts.append(client.timeout)
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client,
                                session_request_limit=2.5)
            memory.start_session()
            memory.finish_session(True)
        self.assertEqual(timeouts, [2.5, 2.5])

    def test_operator_turn_rejects_holmes_memory_without_changing_assessment_status(self):
        from ax_local.worker.project_tools import make_tools
        tools = make_tools({'AX_DELEGATION_OPERATOR': '1', 'AX_DELEGATION_URL': 'http://operator',
                            'AX_DELEGATION_TOKEN': 'test-token'})
        tools['project_inspect']['call'] = Mock(return_value=json.dumps({
            'job': 'holmes-ax-test', 'status': {'succeeded': 1}, 'source_type': 'analysis',
            'report': 'kube-state-metrics failed with exit code 25m'}))
        report = {'status': 'completed', 'answer': 'Assessment complete; diagnosis needs verification',
                  'verification_status': 'failed', 'evidence': ['Holmes returned an unverified diagnosis'],
                  'findings': [{'description': 'Check current pod state', 'scope': 'in_scope', 'status': 'open'}],
                  'remaining_work': [], 'errors': []}
        replies = [
            {'content': None, 'tool_calls': [{'id': 'holmes', 'type': 'function', 'function': {
                'name': 'project_inspect', 'arguments': '{"kind":"holmes","parameters":{"job":"holmes-ax-test"}}'}}]},
            {'content': json.dumps(report)},
            {'content': json.dumps({'memories': [{'kind': 'fact', 'source': 'holmes',
                'quote': 'exit code 25m', 'text': 'kube-state-metrics failed with exit code 25m'}]})},
        ]
        client = Mock()
        client.recall.return_value = []
        state = {}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                   io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())):
            self.assertEqual(run_session(TASK, ROLE, extra_tools=tools, state=state), report['answer'])
        client.remember.assert_not_called()
        tools['project_inspect']['call'].assert_called_once()
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(state['outcome']['verification_status'], 'failed')
        self.assertEqual(state['outcome']['findings'][0]['status'], 'open')
        self.assertEqual(client.session_event.call_args.args[0]['memories_saved'], 0)

    def test_holmes_prose_cannot_be_saved_as_primary_evidence(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        memory.observe('holmes', 'project_inspect', {'kind': 'holmes', 'parameters': {}},
                       '{"report": "kube-state-metrics failed with exit code 25m"}')
        summary = json.loads(memory.summary_messages('done')[1]['content'])
        self.assertEqual(summary['evidence_sources']['holmes']['source_type'], 'analysis')
        for kind in ('fact', 'fix', 'check', 'decision', 'constraint'):
            with self.subTest(kind=kind):
                self.assertEqual(memory.save({'memories': [{
                    'kind': kind, 'source': 'holmes', 'quote': 'exit code 25m',
                    'text': 'kube-state-metrics failed with exit code 25m'}]}), 0)
        memory.client.remember.assert_not_called()

    def test_primary_evidence_retains_bounded_tool_and_time_provenance(self):
        with patch.dict(os.environ, ENV, clear=True), \
             patch.dict(RUNTIME['limits'], {'tool_evidence_count': 1}):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
            memory.observe('old', 'project_inspect', {'kind': 'holmes'}, '{"report":"Error"}')
            memory.observe('pods', 'project_inspect', {'kind': 'pods', 'parameters': {'namespace': 'otel-system'}},
                           '[{"pod":"metrics","ready":true}]')
        summary = json.loads(memory.summary_messages('done')[1]['content'])
        self.assertNotIn('old', summary['evidence_sources'])
        source = summary['evidence_sources']['pods']
        self.assertEqual(source['source_type'], 'observation')
        self.assertEqual(source['tool'], 'project_inspect')
        self.assertEqual(source['inspection_kind'], 'pods')
        self.assertTrue(source['observed_at'])
        self.assertEqual(memory.save({'memories': [{'kind': 'check', 'source': 'pods',
            'quote': '"ready":true', 'text': 'metrics was ready at the observation time'}]}), 1)
        saved = json.loads(memory.client.remember.call_args.args[0])['memories'][0]
        self.assertEqual(saved['provenance'], source)

    def test_observed_tool_results_keep_trace_status_and_only_eligible_evidence(self):
        outputs = [('plain output', False), ('{invalid', False), ('[]', False),
                   ('null', False), ('false', False), ('1', False), ('"text"', False),
                   ('{}', False), ('{"isError": false}', False), ('{"isError": 0}', False),
                   ('{"isError": null}', False), ('{"isError": []}', False),
                   ('{"isError": true}', True), ('{"isError": "failed"}', True),
                   ('{"isError": 1}', True), ('{"isError": ["failed"]}', True)]
        for name in ('bash', 'mcp__cognee__recall'):
            for output, is_error in outputs:
                with self.subTest(name=name, output=output), patch.dict(os.environ, ENV, clear=True):
                    memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
                    memory.observe('call', name, {}, output)
                    self.assertEqual(memory.tools, [{'name': name,
                        'status': 'error' if is_error else 'success', 'output_chars': len(output)}])
                    expected = {'user': TASK}
                    if name == 'bash' and not is_error:
                        expected['call'] = output
                    self.assertEqual(memory.evidence, expected)

    def test_observed_evidence_stays_bounded_after_the_tool_trace_is_full(self):
        with patch.dict(os.environ, ENV, clear=True), \
             patch.dict(MEMORY, {'trace_tool_limit': 1}), \
             patch.dict(RUNTIME['limits'], {'tool_evidence_count': 2}):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
            for call_id in ('first', 'second', 'third'):
                memory.observe(call_id, 'bash', {}, call_id + ' private-password')
            memory.observe('error', 'bash', {}, '{"isError": true}')
            self.assertEqual(memory.evidence, {'user': TASK,
                'second': 'second [REDACTED]', 'third': 'third [REDACTED]'})
            self.assertEqual(memory.tools, [{'name': 'bash', 'status': 'success',
                                            'output_chars': len('first private-password')}])

    def test_automatic_continuation_keeps_authorized_memory_project(self):
        from popot_agents.orchestrator.workflow import WorkflowRun
        workflow = WorkflowRun(RUNTIME['workflow'], TASK)
        workflow.begin()
        workflow.record({'answer': 'continue', 'outcome': {
            'status': 'partial', 'reason': 'agent_reported',
            'evidence': ['Dependency: https://github.com/Vendor/Library/pull/9'],
            'remaining_work': ['Finish the review'], 'errors': []}}, {'messages': []})
        messages = [{'role': 'user', 'content': TASK},
                    {'role': 'assistant', 'content': 'Dependency identified'},
                    {'role': 'user', 'content': workflow.continuation(compact=True)}]
        client = Mock()
        client.recall.return_value = []
        replies = ['done', json.dumps({'memories': [{
            'kind': 'constraint', 'text': 'Review the requested PR',
            'source': 'user', 'quote': 'Review'}]})]
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                 io.BytesIO(json.dumps({'choices': [{'message': {'content': replies.pop(0)}}]}).encode())):
            self.assertEqual(run_session(messages, ROLE, run_context={
                'authorization': workflow.meta['authorization'],
                'assignments': ['Check https://github.com/Vendor/Library/pull/9 for the cause']}), 'done')
        dataset = project_dataset([{'role': 'user', 'content': TASK}])
        self.assertEqual(client.recall.call_args.args[1], dataset)
        self.assertEqual(client.remember.call_args.args[1], dataset)
        self.assertEqual(json.loads(client.remember.call_args.args[0])['references'],
                         ['https://github.com/Owner/Repo/pull/68'])

    def test_authorized_followups_and_ambiguity_control_continuation_memory(self):
        followup = 'Review https://github.com/Else/Other/pull/8'
        for authorization, expected in (
                ([TASK, 'Run checks too'], project_dataset([{'role': 'user', 'content': TASK}])),
                ([TASK, followup], project_dataset([{'role': 'user', 'content': followup}])),
                ([TASK + ' and ' + followup], None)):
            with self.subTest(authorization=authorization):
                client = Mock()
                client.recall.return_value = []
                replies = ['done', '{"memories": []}']
                with patch.dict(os.environ, ENV, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client) as constructor, \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                         io.BytesIO(json.dumps({'choices': [{'message': {'content': replies.pop(0)}}]}).encode())):
                    self.assertEqual(run_session('Continue; evidence https://github.com/Vendor/Library/pull/9',
                        ROLE, run_context={'authorization': authorization}), 'done')
                if expected is None:
                    constructor.assert_not_called()
                else:
                    self.assertEqual(client.recall.call_args.args[1], expected)

    def test_await_tasks_checkpoint_closes_memory_turn_without_error(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call, pending
        helper = AgentReliabilityTests()
        client = Mock()
        client.recall.return_value = []
        with patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}):
            _, state, _ = helper.run_sequence([helper.delegate_call(),
                call('await_tasks', {'session_ids': ['a' * 16]}, 'join')],
                delegate=Mock(return_value=pending()), env={**ENV, 'HARNESS_TURN_TIMEOUT_SECONDS': '900'},
                role={**ROLE, 'tools': ['calculate'], 'memory_project': 'popot-diagnostics'})
        event = client.session_event.call_args.args[0]
        self.assertEqual(state['outcome']['reason'], 'child_pending')
        self.assertEqual(event['status'], 'completed')
        self.assertEqual(event['reason'], 'child_pending')
        self.assertEqual(client.memory_progress.call_args.args[1]['write'], 'skipped')
        self.assertEqual(event['errors'], [])
        client.remember.assert_not_called()

    def test_waiting_for_operator_is_not_a_failed_turn(self):
        for reason in ('publication_approval_required', 'user_input_required'):
            client = Mock()
            with self.subTest(reason=reason), patch.dict(os.environ, ENV, clear=True):
                memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
                memory.start_session()
                memory.outcome = {'status': 'blocked', 'reason': reason, 'errors': ['Waiting']}
                memory.finish_session(False)
                event = client.session_event.call_args.args[0]
                self.assertEqual(event['status'], 'completed')
                self.assertEqual(event['outcome'], 'blocked')
                self.assertEqual(event['reason'], reason)

    def test_checkpoint_is_not_failure_and_outcome_has_no_raw_context(self):
        for reason in ('child_pending', 'work_budget_exhausted'):
            client = Mock()
            with self.subTest(reason=reason), patch.dict(os.environ, ENV, clear=True):
                memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
                memory.start_session()
                memory.outcome = {'status': 'partial', 'reason': reason, 'errors': [],
                                  'evidence': ['private output'], 'remaining_work': ['private task']}
                memory.finish_session(False)
            event = client.session_event.call_args.args[0]
            self.assertEqual(event['status'], 'completed')
            self.assertEqual(event['outcome'], 'partial')
            self.assertEqual(event['reason'], reason)
            self.assertNotIn('private output', json.dumps(event))
            self.assertNotIn('private task', json.dumps(event))

    def test_saved_checkpoint_keeps_open_findings_without_failing_the_turn(self):
        client = Mock()
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            memory.outcome = {'status': 'partial', 'reason': 'work_budget_exhausted',
                              'errors': ['Patch coverage is below target.']}
            memory.finish_session(False)
        event = client.session_event.call_args.args[0]
        self.assertEqual(event['status'], 'completed')
        self.assertEqual(event['outcome'], 'partial')
        self.assertEqual(event['errors'], memory.outcome['errors'])

    def test_blocked_task_is_visible_even_without_error_prose(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
            memory.start_session()
            memory.outcome = {'status': 'blocked', 'reason': 'agent_reported', 'errors': []}
            memory.finish_session(False)
        self.assertEqual(memory.client.session_event.call_args.args[0]['status'], 'failed')

    def test_partial_model_failure_remains_failed_with_redacted_reason(self):
        client = Mock()
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            memory.outcome = {'status': 'partial', 'reason': 'model_request_failed',
                              'errors': ['model timeout private-password']}
            memory.finish_session(False)
        event = client.session_event.call_args.args[0]
        self.assertEqual(event['status'], 'failed')
        self.assertEqual(event['outcome'], 'partial')
        self.assertIn('model timeout', event['errors'][0])
        self.assertNotIn('private-password', json.dumps(event))

    def test_returned_partial_is_forwarded_to_memory(self):
        client = Mock()
        client.recall.return_value = []
        report = {'status': 'partial', 'answer': 'checkpoint', 'evidence': [],
                  'errors': [], 'remaining_work': ['continue checks']}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', return_value=io.BytesIO(
                 json.dumps({'choices': [{'message': {'content': json.dumps(report)}}]}).encode())):
            self.assertEqual(run_session(TASK, ROLE, state={}), 'checkpoint')
        event = client.session_event.call_args.args[0]
        self.assertEqual(event['status'], 'completed')
        self.assertEqual(event['outcome'], 'partial')

    def test_memory_outage_warns_and_main_model_still_completes(self):
        client = Mock()
        client.session_event.side_effect = OSError('private-password')
        state = {}
        content = json.dumps({'status':'completed', 'answer':'Main work verified',
            'evidence':['shell result'], 'errors':[], 'remaining_work':[]})
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', return_value=io.BytesIO(
                 json.dumps({'choices':[{'message':{'content':content}}]}).encode())):
            self.assertEqual(run_session(TASK, ROLE, state=state), 'Main work verified')
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertTrue(state['outcome']['warnings'])
        self.assertEqual(state['outcome']['errors'], [])
        self.assertNotIn('private-password', str(state))
        client.recall.assert_not_called()

    def test_gateway_capture_lowers_effort_and_preserves_room_for_thinking(self):
        client = Mock()
        client.recall.return_value = []
        bodies = []

        def respond(call, **kwargs):
            bodies.append(json.loads(call.data))
            content = 'done' if len(bodies) == 1 else '{"memories":[]}'
            return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop',
                'message': {'content': content}}]}).encode())

        with patch.dict(os.environ, {**ENV, 'HARNESS_UPSTREAM_HOST': 'omniroute',
             'HARNESS_MODEL_PARAMETERS_JSON': json.dumps(
                 {'reasoning_effort': 'max', 'max_tokens': 65536})}, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        self.assertEqual(bodies[0]['reasoning_effort'], 'max')
        self.assertEqual(bodies[0]['max_tokens'], 65536)
        self.assertEqual(bodies[1]['reasoning_effort'], 'low')
        self.assertEqual(bodies[1]['max_tokens'], 65536)
        self.assertNotIn('response_format', bodies[1])

    def test_automatic_recall_passes_its_full_budget_to_the_memory_client(self):
        with patch.dict(os.environ, ENV, clear=True):
            client = Mock()
            client.recall.return_value = []
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.context(20)
        self.assertEqual(client.timeout, 20)
        self.assertEqual(client.recall.call_args.kwargs['timeout_seconds'], 20)

    def test_capture_keeps_model_parameters_and_waits_within_the_turn_deadline(self):
        parameters = {'reasoning': {'enabled': False}, 'chat_template_kwargs': {'enable_thinking': False},
                      'max_tokens': 8192}
        # ax-free summary responses in the three timed-out turns took 123–178s.
        for turn_seconds, provider_seconds in ((600, 178), (240, 156), (180, 123), (60, 40)):
            with self.subTest(turn_seconds=turn_seconds):
                client = Mock()
                client.recall.return_value = []
                bodies, timeouts = [], []
                def respond(call, *, timeout):
                    bodies.append(json.loads(call.data))
                    timeouts.append(timeout)
                    if len(bodies) == 1:
                        content = 'Review remains incomplete'
                    else:
                        if timeout < provider_seconds:
                            raise TimeoutError('summary response arrived after the worker timeout')
                        content = json.dumps({'memories': [
                            {'kind': 'constraint', 'text': 'Review requested', 'source': 'user', 'quote': 'Review'}]})
                    return io.BytesIO(json.dumps({'choices': [{'message': {'content': content}}]}).encode())
                with patch.dict(os.environ, {**ENV, 'HARNESS_TURN_TIMEOUT_SECONDS': str(turn_seconds),
                     'HARNESS_MODEL_PARAMETERS_JSON': json.dumps(parameters)}, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.worker.model_transport.time.monotonic', return_value=0), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
                    self.assertEqual(run_session(TASK, ROLE), 'Review remains incomplete')
                self.assertEqual(bodies[1].get('reasoning'), parameters['reasoning'])
                self.assertEqual(bodies[1].get('chat_template_kwargs'), parameters['chat_template_kwargs'])
                self.assertEqual(bodies[1].get('tool_choice'), 'none')
                self.assertEqual(bodies[1].get('response_format'), {'type': 'json_object'})
                self.assertEqual(bodies[1]['max_tokens'], 2000)
                client.remember.assert_called_once()
                self.assertEqual(timeouts[1], min(MEMORY['timeouts']['memory_summary_seconds'],
                                                  turn_seconds - MEMORY['timeouts']['memory_capture_margin_seconds']))

    def test_ollama_cloud_capture_disables_thinking_only_for_summary(self):
        client = Mock()
        client.recall.return_value = []
        bodies = []
        def respond(call, **kwargs):
            body = json.loads(call.data)
            bodies.append(body)
            content = 'done' if len(bodies) == 1 else '{"memories":[]}'
            return io.BytesIO(json.dumps({'choices': [{'finish_reason': 'stop',
                'message': {'content': content}}]}).encode())
        parameters = {'reasoning': {'effort': 'high'}, 'temperature': 0.7}
        with patch.dict(os.environ, {**ENV, 'HARNESS_BASE_URL': 'http://proxy.test/v1',
             'HARNESS_UPSTREAM_HOST': 'ollama.com',
             'HARNESS_MODEL_PARAMETERS_JSON': json.dumps(parameters)}, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        self.assertEqual(bodies[0]['reasoning'], {'effort': 'high'})
        self.assertEqual(bodies[0]['temperature'], 0.7)
        self.assertEqual(bodies[1]['reasoning_effort'], 'none')
        self.assertNotIn('reasoning', bodies[1])
        self.assertNotIn('response_format', bodies[1])
        self.assertEqual(bodies[1]['temperature'], 0)
        client.remember.assert_not_called()

    def test_non_object_summary_reply_is_retried_before_memory_write(self):
        client = Mock()
        client.recall.return_value = []
        replies = [{'choices': [{'message': {'content': 'done'}}]}, [],
                   {'choices': [{'message': {'content': '{"memories":[]}'}}]}]
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                   io.BytesIO(json.dumps(replies.pop(0)).encode())) as model:
            self.assertEqual(run_session(TASK, ROLE), 'done')
        self.assertEqual(model.call_count, 3)
        client.remember.assert_not_called()

    def test_truncated_summary_is_retried_even_if_its_json_parses(self):
        for recovered in (True, False):
            with self.subTest(recovered=recovered):
                client = Mock()
                client.recall.return_value = []
                note = json.dumps({'memories': [{'kind': 'constraint', 'text': 'Review requested',
                    'source': 'user', 'quote': 'Review'}]})
                replies = [{'choices': [{'message': {'content': 'done'}}]}] + [
                    {'choices': [{'finish_reason': reason, 'message': {
                        'content': note, 'reasoning': 'private reasoning must not be logged'}}]}
                    for reason in ('length', 'stop' if recovered else 'length')]
                with patch.dict(os.environ, ENV, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.progress.trace_event') as trace, \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                           io.BytesIO(json.dumps(replies.pop(0)).encode())) as model:
                    self.assertEqual(run_session(TASK, ROLE), 'done')
                self.assertEqual(model.call_count, 3)
                self.assertEqual(client.remember.call_count, int(recovered))
                response_events = [c.kwargs for c in trace.call_args_list
                                   if c.args[0] == 'memory_summary_response']
                self.assertEqual(response_events[0]['finish_reason'], 'length')
                self.assertEqual(response_events[0]['content_chars'], len(note))
                self.assertNotIn('private reasoning must not be logged', str(trace.call_args_list))
                self.assertIn('truncated_summary', str(trace.call_args_list))

    def test_hybrid_search_reports_fallback_without_injecting_routing_details(self):
        client = Mock()
        client.recall.return_value = {'mode': 'HYBRID', 'fallback': 'graph_timeout',
                                      'hits': [{'text': 'Original document', 'retrieval': 'chunks'}]}
        with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, recall_mode='HYBRID'):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            context = memory.context(20)
        self.assertIn('Original document', context)
        self.assertNotIn('graph_timeout', context)
        self.assertTrue(client.recall.call_args.kwargs['details'])
        self.assertEqual(client.recall.call_args.kwargs['mode'], 'HYBRID')
        inspection = client.memory_progress.call_args.args[1]['inspection']
        self.assertEqual(inspection['fallback'], 'graph_timeout')
        self.assertEqual(inspection['results'][0]['retrieval'], 'chunks')

    def test_all_oversized_results_do_not_count_as_useful(self):
        client = Mock()
        client.recall.return_value = [{'text': 'x' * 100}]
        with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, chunk_chars=30):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            self.assertEqual(memory.context(20), '')
        self.assertEqual(memory.progress['read'], 'empty')
        self.assertEqual(memory.progress['inspection']['results'][0]['decision'], 'record_limit')

    def test_project_paths_extracts_relative_paths_and_ignores_invalid_tokens(self):
        text = (
            'See src/real.py, ./src/other.py and src/a-b/c_d.py. '
            'Ignore /src/abs.py, src//double.py, src/README, '
            'src/.py and README.py; keep src/foo.py-extra and '
            'src/foo.py/./bar.'
        )
        self.assertEqual(
            list(_project_paths(text)),
            [
                'src/real.py',
                './src/other.py',
                'src/a-b/c_d.py',
                'src/foo.py',
                'src/foo.py',
            ],
        )

    def test_recall_matches_only_subsequent_successful_calls_with_new_paths(self):
        client = Mock()
        client.recall.return_value = [{'text': 'See ' + path} for path in
            ['src/real.py', 'src/known.py', 'src/missing.py', 'src/other.py', 'src/real.py']]
        messages = [{'role':'user', 'content':TASK + ' src/known.py'}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, messages, client=client)
            memory.start_session()
            recalled = memory.context(60)
            calls = [{'id': key, 'function': {'name':'read_file'}} for key in ('real', 'known', 'missing')]
            memory.record_request('a'*32, [*messages, {'role':'user','content':recalled}],
                {'choices':[{'message':{'tool_calls':calls}}]}, None, 1)
            for key in ('real', 'known', 'missing', 'other'):
                memory.observe(key, 'read_file', {'path': 'src/' + key + '.py'},
                               '{"isError":true}' if key == 'missing' else 'contents')
            memory.finish_session(True)
        snapshot = client.memory_progress.call_args.args[1]
        records = snapshot['inspection']['results']
        self.assertEqual([r.get('action_match') for r in records],
                         ['read_file', None, None, None, None])
        self.assertNotIn('src/real.py', str(snapshot))

    def test_recall_matches_dot_slash_paths_in_both_directions(self):
        client = Mock()
        client.recall.return_value = [{'text': 'See ./src/other.py'}, {'text': 'Check ././src/alpha.py'}]
        messages = [{'role': 'user', 'content': TASK}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, messages, client=client)
            recalled = memory.context(60)
            calls = [{'id': key, 'function': {'name': 'read_file'}} for key in ('from-memory', 'from-action')]
            memory.record_request('a' * 32, [*messages, {'role': 'user', 'content': recalled}],
                                  {'choices': [{'message': {'tool_calls': calls}}]}, None, 1)
            memory.observe('from-memory', 'read_file', {'path': 'src/other.py'}, 'contents')
            memory.observe('from-action', 'read_file', {'path': './src/alpha.py'}, 'contents')
        records = memory.progress['inspection']['results']
        self.assertEqual([r.get('action_match') for r in records], ['read_file', 'read_file'])
        self.assertEqual(set(memory.recalled_paths), {'src/other.py', 'src/alpha.py'})

    def test_recall_matches_checkout_fallback_action_path(self):
        client = Mock()
        client.recall.return_value = [{'text': 'See src/other.py'}]
        messages = [{'role': 'user', 'content': TASK}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, messages, client=client)
            memory.checkout_directory = '/workspace/checkout'
            recalled = memory.context(60)
            calls = [{'id': 'fallback', 'function': {'name': 'read_file'}}]
            memory.record_request('a' * 32, [*messages, {'role': 'user', 'content': recalled}],
                                  {'choices': [{'message': {'tool_calls': calls}}]}, None, 1)
            memory.observe('fallback', 'read_file', {'path': '/workspace/checkout/src/other.py'}, 'contents')
        records = memory.progress['inspection']['results']
        self.assertEqual([r.get('action_match') for r in records], ['read_file'])

    def test_only_new_successful_checks_match_recalled_paths(self):
        client = Mock()
        reports = {'fresh': {'exit_code': 0}, 'failed': {'exit_code': 1},
                   'cached': {'exit_code': 0, 'reused': True}, 'skipped': {'exit_code': 0, 'executed': False}}
        client.recall.return_value = [{'text': f'Run tests/{key}.py'} for key in reports]
        messages = [{'role': 'user', 'content': TASK}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, messages, client=client)
            recalled = memory.context(60)
            calls = [{'id': key, 'function': {'name': 'run_checks'}} for key in reports]
            memory.record_request('a' * 32, [*messages, {'role': 'user', 'content': recalled}],
                                  {'choices': [{'message': {'tool_calls': calls}}]}, None, 1)
            for key, report in reports.items():
                memory.observe(key, 'run_checks', {'command': ['pytest', f'tests/{key}.py']}, json.dumps(report))
        records = memory.progress['inspection']['results']
        self.assertEqual([r.get('action_match') for r in records], ['run_checks', None, None, None])
        self.assertEqual(memory.reused_checks, 1)
        self.assertIsNotNone(memory.first_action_ms)

    def test_recall_distinguishes_retrieved_empty_and_warming_up(self):
        for result, outcome, count in [
                ([{'text': 'Verified fact'}], 'retrieved', 1),
                ([], 'empty', 0),
                ({'status': 'empty', 'memories': []}, 'empty', 0),
                ([{'source': 'system', 'status': 'memory_warming_up',
                   'text': 'Memory is still warming up'}], 'warming_up', 0)]:
            with self.subTest(outcome=outcome), patch.dict(os.environ, ENV, clear=True), \
                 patch('popot_agents.worker.turn_memory.trace') as trace:
                client = Mock()
                client.recall.return_value = result
                memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
                context = memory.context(60)
                self.assertEqual(bool(context), bool(count))
                self.assertEqual(memory.tools[-1]['recall_outcome'], outcome)
                self.assertEqual(memory.tools[-1]['chunks'], count)
                trace.assert_called_with('memory_recalled', dataset=memory.dataset,
                                         chunks=count, outcome=outcome)

    def test_incomplete_results_save_only_evidence_backed_findings(self):
        for status, rounds in (('partial', 40), ('blocked', 40), ('partial', 1)):
            with self.subTest(status=status, rounds=rounds):
                client = Mock()
                client.recall.return_value = []
                state = {}
                replies = [
                    {'tool_calls': [{'id': 'proof', 'function': {
                        'name': 'calculate', 'arguments': '{"expression":"2+2"}'}}]},
                    {'content': json.dumps({'status': status, 'answer': 'Verification pending',
                        'evidence': ['4'], 'remaining_work': ['publish'], 'errors': []})},
                    {'content': json.dumps({'memories': [
                        {'kind': 'check', 'text': 'Calculation returned 4', 'source': 'proof', 'quote': '4'},
                        {'kind': 'fact', 'text': 'Intermediate result 4', 'source': 'proof', 'quote': '4'},
                        {'kind': 'fix', 'text': 'Corrected expression returned 4', 'source': 'proof', 'quote': '4'},
                        {'kind': 'fix', 'text': 'Corrected expression returned 4', 'source': 'proof', 'quote': '4'},
                        {'kind': 'fact', 'text': 'Invented', 'source': 'proof', 'quote': 'not observed'}]})}]
                with patch.dict(os.environ, ENV, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=lambda *a, **kw:
                           io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())):
                    run_session(TASK, {**ROLE, 'tools': ['calculate'], 'max_tool_rounds': rounds}, state=state)
                client.remember.assert_called_once()
                record = json.loads(client.remember.call_args.args[0])
                self.assertEqual(record['task_status'], status)
                self.assertEqual(len(record['memories']), 1)
                self.assertEqual(record['memories'][0]['kind'], 'fix')
                self.assertEqual(state['outcome']['status'], status)
                self.assertEqual(client.session_event.call_args.args[0]['memories_saved'], 1)

    def test_blocked_result_survives_capture_timeout_or_exhausted_budget(self):
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                client = Mock()
                client.recall.return_value = []
                state, clock = {}, [0]
                report = {'status': 'blocked', 'answer': 'Missing permission',
                          'evidence': [], 'remaining_work': ['publish'], 'errors': []}
                def respond(*args, **kwargs):
                    clock[0] = 55 if exhausted else 0
                    return io.BytesIO(json.dumps({'choices': [{'message': {
                        'content': json.dumps(report)}}]}).encode())
                with patch.dict(os.environ, ENV, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: clock[0]), \
                     patch('popot_agents.progress.trace_event') as trace, \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond) as model:
                    # The summary endpoint fails independently of the task response.
                    def dispatch(*args, **kwargs):
                        if model.call_count > 1:
                            raise TimeoutError()
                        return respond(*args, **kwargs)
                    model.side_effect = dispatch
                    self.assertEqual(run_session(TASK, ROLE, state=state), 'Missing permission')
                self.assertEqual(state['outcome']['status'], 'blocked')
                client.remember.assert_not_called()
                events = [call.args[0] for call in trace.call_args_list]
                self.assertIn('memory_skipped' if exhausted else 'memory_capture_failed', events)
                self.assertEqual(model.call_count, 1 if exhausted else 3)

    def test_summary_retries_only_transient_provider_failures_before_saving_once(self):
        from urllib.error import HTTPError, URLError

        for exc, recover in [(HTTPError('http://model', 503, 'unavailable', {}, None), True),
                             (URLError(TimeoutError()), True), (TimeoutError(), True),
                             (HTTPError('http://model', 429, 'busy', {'Retry-After': '300'}, None), False),
                             (HTTPError('http://model', 401, 'unauthorized', {}, None), False)]:
            with self.subTest(error=str(exc)), patch.dict(os.environ, ENV, clear=True):
                client = Mock()
                client.recall.return_value = []
                def reply(content):
                    return io.BytesIO(json.dumps({'choices': [{'message': {'content': content}}]}).encode())
                responses = [reply('Task result'), exc, reply(json.dumps({'memories': [{
                    'kind': 'constraint', 'text': 'Review requested', 'source': 'user', 'quote': 'Review'}]}))]
                with patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
                     patch('popot_agents.progress.trace_event') as trace, \
                     patch('popot_agents.worker.model_transport.time.sleep'), \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=responses) as endpoint:
                    self.assertEqual(run_session(TASK, ROLE), 'Task result')
                self.assertEqual(endpoint.call_count, 3 if recover else 2)
                self.assertEqual(client.remember.call_count, int(recover))
                if not recover:
                    step = client.session_event.call_args.args[0]['tools'][-1]
                    failure = next(c.kwargs for c in trace.call_args_list if c.args[0] == 'memory_capture_failed')
                    self.assertEqual(failure['http_status'], exc.code)
                    self.assertEqual(step['phase'], 'summary')

    def test_full_tool_journal_still_records_capture_failure(self):
        with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, trace_tool_limit=2):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
            memory.tools = [{'name': 'cognee.recall', 'status': 'success'}, {'name': 'bash', 'status': 'success'}]
            memory.capture_failed(TimeoutError())
        self.assertEqual([s['name'] for s in memory.tools], ['cognee.recall', 'memory.capture'])
        self.assertEqual(memory.tools[-1]['phase'], 'summary')

    def test_summary_timeout_retry_preserves_turn_deadline(self):
        from urllib.request import Request
        from popot_agents.worker.model_transport import _request_memory_summary

        for deadline, expected in ((550, [240, 240]), (245, [240, 4.5]), (12, [12])):
            clock = [0.0]
            timeouts = []
            def request_summary(_request, *, timeout):
                timeouts.append(timeout)
                if len(timeouts) == 1:
                    clock[0] += timeout
                    raise TimeoutError()
                return io.BytesIO(b'{}')
            def sleep(seconds):
                clock[0] += seconds
            with self.subTest(deadline=deadline), patch.dict(MEMORY['timeouts'], memory_summary_seconds=240), \
                 patch('popot_agents.worker.model_transport.time.monotonic', side_effect=lambda: clock[0]), \
                 patch('popot_agents.worker.model_transport.time.sleep', side_effect=sleep), \
                 patch('popot_agents.worker.model_transport.request.urlopen', side_effect=request_summary):
                call = Request('http://model/v1/chat/completions')
                if len(expected) == 1:
                    with self.assertRaises(TimeoutError):
                        _request_memory_summary(call, 'test-model', 'test-project', 1, deadline)
                else:
                    self.assertEqual(_request_memory_summary(call, 'test-model', 'test-project', 1, deadline), {})
                self.assertEqual(timeouts, expected)

    def test_summary_connection_reset_retries_once_without_repeating_memory_write(self):
        client = Mock()
        client.recall.return_value = []
        report = {'status': 'completed', 'answer': 'Review complete',
                  'evidence': ['checked'], 'remaining_work': [], 'errors': []}
        summary = {'memories': [{'kind': 'constraint', 'text': 'Review the PR',
                                 'source': 'user', 'quote': 'Review https://github.com/Owner/Repo/pull/68'}]}
        calls = []
        def respond(*args, **kwargs):
            calls.append(args[0])
            if len(calls) == 2:
                raise ConnectionResetError('model connection reset')
            content = report if len(calls) == 1 else summary
            return io.BytesIO(json.dumps({'choices': [{'message': {
                'content': json.dumps(content)}, 'finish_reason': 'stop'}]}).encode())
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.progress.trace_event') as trace:
            self.assertEqual(run_session(TASK, ROLE, state={}), 'Review complete')
        self.assertEqual(len(calls), 3)
        client.remember.assert_called_once()
        retries = [call.kwargs['reason'] for call in trace.call_args_list if call.args[0] == 'memory_summary_retry']
        self.assertEqual(retries, ['connection_reset'])

    def test_summary_connection_reset_on_retry_is_raised_without_further_attempts(self):
        client = Mock()
        client.recall.return_value = []
        report = {'status': 'completed', 'answer': 'Review complete',
                  'evidence': ['checked'], 'remaining_work': [], 'errors': []}
        calls = []
        def respond(*args, **kwargs):
            calls.append(args[0])
            if len(calls) == 1:
                return io.BytesIO(json.dumps({'choices': [{'message': {
                    'content': json.dumps(report)}, 'finish_reason': 'stop'}]}).encode())
            raise ConnectionResetError('model connection reset')
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.progress.trace_event') as trace:
            self.assertEqual(run_session(TASK, ROLE, state={}), 'Review complete')
        events = [call.args[0] for call in trace.call_args_list]
        self.assertEqual(len(calls), 3)
        client.remember.assert_not_called()
        self.assertEqual(events.count('memory_summary_retry'), 1)
        self.assertIn('memory_capture_failed', events)

    def test_memory_write_connection_reset_is_not_replayed(self):
        client = Mock()
        client.recall.return_value = []
        client.remember.side_effect = ConnectionResetError('write outcome unknown')
        report = {'status': 'completed', 'answer': 'Review complete',
                  'evidence': ['checked'], 'remaining_work': [], 'errors': []}
        summary = {'memories': [{'kind': 'constraint', 'text': 'Review the PR',
                                 'source': 'user', 'quote': 'Review https://github.com/Owner/Repo/pull/68'}]}
        replies = [report, summary]
        def respond(*args, **kwargs):
            content = replies.pop(0)
            return io.BytesIO(json.dumps({'choices': [{'message': {
                'content': json.dumps(content)}, 'finish_reason': 'stop'}]}).encode())
        state = {}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond), \
             patch('popot_agents.progress.trace_event') as trace:
            self.assertEqual(run_session(TASK, ROLE, state=state), 'Review complete')
        self.assertEqual(state['outcome']['status'], 'completed')
        client.remember.assert_called_once()
        failures = [call.kwargs for call in trace.call_args_list
                    if call.args[0] == 'memory_capture_failed']
        self.assertEqual(failures[0]['phase'], 'save')

    def test_role_default_project_enables_memory_without_a_task_tag(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory({**ROLE,'memory_project':'popot-agents'},
                [{'role':'user','content':'Analyze local service health.'}], client=Mock())
        self.assertTrue(memory.enabled)
        self.assertEqual(memory.dataset,'popot-agents')

    def test_default_project_does_not_override_ambiguous_user_projects(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory({**ROLE,'memory_project':'popot-agents'},
                [{'role':'user','content':'Compare https://github.com/a/one and https://github.com/b/two'}],
                client=Mock())
        self.assertFalse(memory.enabled)

    def test_recall_keeps_provenance_when_ingested_text_is_clean(self):
        client = Mock()
        record = {'recorded_at': '2026-10-10', 'references': ['https://github.com/a/b/pull/70'],
                  'trust': 'historical; verify', 'memories': [{'text': 'Retry takes 60 seconds',
                                                            'evidence_quote': 'WAIT = 60'}]}
        client.recall.return_value = [{'text': 'Retry takes 60 seconds', 'raw': {
            'external_metadata': json.dumps({'popot_memory': {'version': 2, 'record': record}})}}]
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
        context = memory.context(60)
        for value in ('2026-10-10', 'https://github.com/a/b/pull/70', 'WAIT = 60', 'historical; verify'):
            self.assertIn(value, context)

    def test_session_records_tools_usage_and_failure_without_raw_content(self):
        client = Mock()
        with patch.dict(os.environ, {**ENV, 'HARNESS_CHAT_ID': 'a' * 16}, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            memory.start_session()
            memory.observe('call-1', 'bash', {'command': 'secret command'}, 'private output')
            memory.record_usage({'usage': {'prompt_tokens': 12, 'completion_tokens': 4, 'cost': 0.002}})
            memory.finish_session(False)
        start, finish = [c.args[0] for c in client.session_event.call_args_list]
        self.assertEqual(start['status'], 'running')
        self.assertEqual(finish['status'], 'failed')
        self.assertEqual(start['session_id'], finish['session_id'])
        self.assertIn('a' * 16, start['session_id'])
        self.assertEqual(finish['tokens_in'], 12)
        self.assertEqual(finish['cost_usd'], 0.002)
        self.assertEqual(finish['tools'][0]['name'], 'bash')
        self.assertNotIn('private output', json.dumps(finish))
        self.assertNotIn('secret command', json.dumps(finish))

    def test_journal_outage_does_not_discard_a_successful_answer(self):
        client = Mock()
        client.session_event.side_effect = RuntimeError('unavailable')
        client.recall.return_value = []
        replies = [{'choices': [{'message': {'content': 'done'}}]},
                   {'choices': [{'message': {'content': '{"memories":[]}'}}]}]
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   side_effect=lambda *a, **kw: io.BytesIO(json.dumps(replies.pop(0)).encode())):
            self.assertEqual(run_session(TASK, ROLE), 'done')

    def test_summary_accepts_json_arrays_objects_and_text_content_blocks(self):
        item = {'kind': 'decision', 'text': 'Use scoped memory', 'source': 'user', 'quote': 'Review'}
        for content in (json.dumps([item]), json.dumps({'memories': [item]}),
                        '```json\n' + json.dumps([item]) + '\n```',
                        [{'type': 'text', 'text': json.dumps([item])}]):
            with self.subTest(content=type(content).__name__):
                self.assertEqual(parse_summary(content), {'memories': [item]})
        for content in (None, 'null', '123', '{}', '{"memories":"bad"}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                parse_summary(content)

    def test_summary_recovers_only_a_complete_memories_array_with_a_wrong_outer_brace(self):
        item = {'kind': 'constraint', 'text': 'Keep the literal ]} in the output',
                'source': 'user', 'quote': 'Review'}
        summary = {'memories': [item]}
        encoded = json.dumps(summary)
        for content in (encoded[:-1], encoded + '}'):
            with self.subTest(content=content):
                self.assertEqual(parse_summary(content), summary)
        for content in (encoded[:-2], encoded + '}}', encoded + encoded, encoded + ' extra',
                        '{"memories": [{"text": "unfinished ]', '{"memories": [1,]'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                parse_summary(content)

    def test_empty_model_summary_is_retried_without_reexecuting_task(self):
        client = Mock()
        client.recall.return_value = []
        replies = [
            {'choices': [{'message': {'content': 'done'}}]},
            {'choices': [{'message': {'content': None}}]},
            {'choices': [{'message': {'content': json.dumps([
                {'kind': 'constraint', 'text': 'Review PR 68', 'source': 'user', 'quote': 'Review'}])}}]},
        ]
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   side_effect=lambda *a, **kw: io.BytesIO(json.dumps(replies.pop(0)).encode())) as model:
            self.assertEqual(run_session(TASK, ROLE), 'done')
        self.assertEqual(model.call_count, 3)
        client.remember.assert_called_once()

    def test_scope_tracks_repo_switches_and_followups_but_rejects_ambiguity(self):
        messages = [{'role': 'user', 'content': TASK}]
        original = project_dataset(messages)
        self.assertRegex(original, r'^github-owner-repo-[0-9a-f]{16}$')
        messages.append({'role': 'user', 'content': 'Run the checks too'})
        self.assertEqual(project_dataset(messages), original)
        messages.append({'role': 'user', 'content': 'https://github.com/Else/Other.git'})
        self.assertRegex(project_dataset(messages), r'^github-else-other-[0-9a-f]{16}$')
        messages.append({'role': 'user', 'content': TASK + ' https://github.com/Else/Other'})
        self.assertIsNone(project_dataset(messages))
        self.assertIsNone(project_dataset([{'role': 'user', 'content': 'hello'}]))
        self.assertEqual(project_dataset([{'role': 'user', 'content': '[project: popot-agents] fix tests'}]), 'popot-agents')

    def test_repository_scope_is_unique_and_ignores_sentence_punctuation(self):
        def dataset(url):
            return project_dataset([{'role': 'user', 'content': f'Review {url}'}])

        dotted = dataset('https://github.com/Owner/foo.bar')
        hyphenated = dataset('https://github.com/Owner/foo-bar')
        self.assertNotEqual(dotted, hyphenated)
        self.assertEqual(dataset('https://github.com/Owner/foo.bar.'), dotted)
        self.assertEqual(dataset('https://github.com/Owner/foo.bar.git/pull/6'), dotted)
        self.assertNotEqual(dataset('https://github.com/a-b/c'),
                            dataset('https://github.com/a/b-c'))

    def test_secrets_are_removed_from_queries_and_summaries(self):
        with patch.dict(os.environ, {'GITHUB_PERSONAL_ACCESS_TOKEN': 'test-secret'}, clear=True):
            result = scrub('token test-secret password=unknown-secret ghp_abcdefghijklmnopqrstuvwx')
        for secret in ('test-secret', 'unknown-secret', 'ghp_abcdefghijklmnopqrstuvwx'):
            self.assertNotIn(secret, result)

    def test_only_supported_durable_items_are_saved_with_provenance(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        memory.observe('check-1', 'bash', {}, '12 tests passed')
        items = {'memories': [
            {'kind': 'check', 'text': '12 tests passed', 'source': 'check-1', 'quote': '12 tests passed'},
            {'kind': 'fix', 'text': 'Invented fix', 'source': 'missing', 'quote': 'done'},
            {'kind': 'fact', 'text': 'Invented claim', 'source': 'check-1', 'quote': 'not in output'},
            {'kind': 'chat', 'text': 'hello', 'source': 'user', 'quote': 'Review'},
        ]}
        self.assertEqual(memory.save(items), 1)
        text, dataset = memory.client.remember.call_args.args
        self.assertEqual(dataset, project_dataset([{'role': 'user', 'content': TASK}]))
        self.assertIn('12 tests passed', text)
        self.assertIn('check-1', text)
        self.assertIn('https://github.com/Owner/Repo/pull/68', text)
        self.assertNotIn('Invented', text)

    def test_saved_references_exclude_sentence_punctuation(self):
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK + ', check it.'}], client=Mock())
        memory.observe('check', 'bash', {}, 'passed')
        memory.save({'memories': [{'kind': 'check', 'text': 'Check passed', 'source': 'check', 'quote': 'passed'}]})
        record = json.loads(memory.client.remember.call_args.args[0])
        self.assertEqual(record['references'], ['https://github.com/Owner/Repo/pull/68'])

    def test_saved_references_exclude_markdown_and_escaped_newlines(self):
        url = 'https://github.com/Owner/Repo/pull/68'
        query = 'https://github.com/Owner/Repo/blob/fix/path.py?plain=1#L10-L20'
        task = (f'Review `{url}` and **{url}**. Sources: {url}\\nChild, '
                f'{url}\\n\\nTest, [{query}]({query}). '
                'Ignore https://github.com/…/pull/68, https://github.com/Owner` '
                'and https://github.com/.')
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': task}], client=Mock())
        memory.observe('check', 'bash', {}, 'passed')
        memory.save({'memories': [{'kind': 'check', 'text': 'Check passed',
                                  'source': 'check', 'quote': 'passed'}]})
        record = json.loads(memory.client.remember.call_args.args[0])
        self.assertEqual(record['references'], [url, query])

    def test_saved_references_preserve_path_characters_queries_and_fragments(self):
        urls = ['https://github.com/Owner/Repo?tab=readme-ov-file#usage',
                'https://github.com/Owner/Repo/blob/main/docs/пример@v2:notes.md#usage']
        with patch.dict(os.environ, ENV, clear=True):
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': ' '.join(urls)}], client=Mock())
        memory.observe('check', 'bash', {}, 'passed')
        memory.save({'memories': [{'kind': 'check', 'text': 'Check passed',
                                  'source': 'check', 'quote': 'passed'}]})
        record = json.loads(memory.client.remember.call_args.args[0])
        self.assertEqual(record['references'], urls)

    def test_runtime_reads_before_model_and_saves_curated_summary_after_answer(self):
        client = Mock()
        client.recall.return_value = [{'text': 'Use unittest for this repo.'}]
        replies = [
            {'choices': [{'message': {'content': 'Confirmed the requested review scope.'}}]},
            {'choices': [{'message': {'content': json.dumps({'memories': [
                {'kind': 'constraint', 'text': 'Review PR 68', 'source': 'user', 'quote': 'Review'}]})}}]},
        ]
        bodies = []
        def respond(call, **kwargs):
            bodies.append(json.loads(call.data))
            return io.BytesIO(json.dumps(replies.pop(0)).encode())
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'Confirmed the requested review scope.')
        client.recall.assert_called_once()
        self.assertIn('Use unittest', json.dumps(bodies[0]['messages']))
        self.assertIn('Historical', json.dumps(bodies[0]['messages']))
        self.assertEqual(client.remember.call_count, 1)

    def test_memory_outage_does_not_fail_the_task(self):
        client = Mock()
        client.recall.side_effect = RuntimeError('private-password')
        replies = [io.BytesIO(b'{"choices":[{"message":{"content":"done"}}]}'),
                   TimeoutError('private-password')]
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=replies):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        client.remember.assert_not_called()

    def test_roles_without_memory_do_not_connect(self):
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory') as client:
            memory = TurnMemory({}, [{'role': 'user', 'content': TASK}])
            self.assertFalse(memory.enabled)
        client.assert_not_called()

    def test_memory_tools_cannot_switch_projects_or_bypass_curated_capture(self):
        client = Mock()
        client.recall.return_value = []
        calls = []
        replies = [
            {'choices': [{'message': {'tool_calls': [{'id': 'read-1', 'function': {
                'name': 'mcp__cognee__recall', 'arguments': '{"query":"facts","dataset_name":"other"}'}}]}}]},
            {'choices': [{'message': {'content': 'done'}}]},
            {'choices': [{'message': {'content': '{"memories":[]}'}}]},
        ]
        def respond(call, **kwargs):
            calls.append(json.loads(call.data))
            return io.BytesIO(json.dumps(replies.pop(0)).encode())
        tools = {f'mcp__cognee__{name}': {'server': 'cognee', 'native_name': name,
                 'schema': {'type': 'function', 'function': {'name': f'mcp__cognee__{name}'}}}
                 for name in ['recall', 'remember']}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value=tools), \
             patch('popot_agents.worker.mcp_client.call_tool', return_value='[]') as tool, \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        tool.assert_not_called()
        self.assertNotIn('mcp__cognee__remember', json.dumps(calls[0]['tools']))
        self.assertIn('isError', calls[1]['messages'][-1]['content'])

    def test_memory_tool_schema_pins_the_runtime_project(self):
        client = Mock()
        client.recall.return_value = []
        calls = []
        replies = [
            {'choices': [{'message': {'content': 'done'}}]},
            {'choices': [{'message': {'content': '{"memories":[]}'}}]},
        ]
        def respond(call, **kwargs):
            calls.append(json.loads(call.data))
            return io.BytesIO(json.dumps(replies.pop(0)).encode())
        tools = {'mcp__cognee__recall': {'server': 'cognee', 'native_name': 'recall',
            'schema': {'type': 'function', 'function': {'name': 'mcp__cognee__recall',
                'parameters': {'type': 'object', 'properties': {
                    'query': {'type': 'string'}, 'dataset_name': {'type': 'string'}},
                    'required': ['query', 'dataset_name']}}}}}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value=tools), \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        schema = next(t for t in calls[0]['tools'] if t['function']['name'] == 'mcp__cognee__recall')
        self.assertEqual(schema['function']['parameters']['properties']['dataset_name']['enum'],
                         [project_dataset([{'role': 'user', 'content': TASK}])])
        self.assertNotIn('enum', tools['mcp__cognee__recall']['schema']['function']['parameters']
                         ['properties']['dataset_name'], 'Shared discovery cache must not retain another project')

    def test_linked_recall_keeps_automatic_reads_status_and_capture_on_primary(self):
        primary = project_dataset([{'role': 'user', 'content': TASK}])
        tools = {}
        for native in ('recall', 'memory_status', 'remember', 'code_dependencies'):
            name = 'mcp__cognee__' + native
            tools[name] = {'server': 'cognee', 'native_name': native, 'schema': {'type': 'function',
                'function': {'name': name, 'parameters': {'type': 'object', 'properties': {
                    'dataset_name': {'type': 'string', 'default': 'unrelated'}}}}}}
        client = Mock()
        client.recall.return_value = []
        requests = []
        def action(native, **arguments):
            return {'tool_calls': [{'id': native + '-' + arguments.get('dataset_name', 'default'), 'function': {
                'name': 'mcp__cognee__' + native, 'arguments': json.dumps(arguments)}}]}
        replies = iter([
            action('recall', query='facts', dataset_name='local'),
            action('memory_status', dataset_name='local'),
            action('code_dependencies', query='core', dataset_name='unrelated'),
            action('code_dependencies', query='core', dataset_name='local'),
            action('recall', query='facts', dataset_name='unrelated'),
            action('recall', query='facts'),
            {'content': 'done'},
            {'content': json.dumps({'memories': [{'kind': 'constraint', 'text': 'Review the requested PR',
                                                    'source': 'user', 'quote': 'Review'}]})},
        ])
        def respond(req, **kwargs):
            requests.append(json.loads(req.data))
            return io.BytesIO(json.dumps({'choices': [{'message': next(replies)}]}).encode())
        with patch.dict(os.environ, ENV, clear=True), \
             patch.dict(MEMORY, recall_groups=[['local', primary, 'archive'], ['unrelated', 'another']]), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value=tools), \
             patch('popot_agents.worker.mcp_client.call_tool', return_value='[]') as tool, \
             patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
            self.assertEqual(run_session(TASK, ROLE), 'done')
        schema = {t['function']['name']: t['function']['parameters']['properties']['dataset_name']
                  for t in requests[0]['tools'] if t['function']['name'].startswith('mcp__cognee__')}
        self.assertEqual(schema['mcp__cognee__recall']['enum'], [primary, 'local', 'archive'])
        self.assertEqual(schema['mcp__cognee__recall']['default'], primary)
        self.assertEqual(schema['mcp__cognee__memory_status']['enum'], [primary])
        self.assertEqual(schema['mcp__cognee__code_dependencies']['enum'], [primary, 'local', 'archive'])
        self.assertNotIn('mcp__cognee__remember', schema)
        self.assertEqual([(c.args[1], c.args[2]['dataset_name']) for c in tool.call_args_list],
                         [('recall', 'local'), ('code_dependencies', 'local'), ('recall', primary)])
        self.assertEqual(client.recall.call_args.args[1], primary)
        self.assertEqual(client.remember.call_args.args[1], primary)

    def test_failed_task_never_captures_memory(self):
        client = Mock()
        client.recall.return_value = []
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools', return_value={}), \
             patch('popot_agents.worker.model_transport.request.urlopen', return_value=io.BytesIO(b'{}')):
            with self.assertRaisesRegex(RuntimeError, 'no answer'):
                run_session(TASK, ROLE)
        client.remember.assert_not_called()
        self.assertEqual(client.session_event.call_args.args[0]['status'], 'failed')

    def test_recall_failure_reports_redacted_cause_and_remains_optional(self):
        client = Mock()
        client.recall.side_effect = RuntimeError('HTTP 503 private-password')
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.trace') as trace:
            memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
            self.assertEqual(memory.context(10), '')
        event = next(c.kwargs for c in trace.call_args_list if c.args[0] == 'memory_recall_failed')
        self.assertIn('HTTP 503', event['error'])
        self.assertNotIn('private-password', event['error'])

    def test_optional_model_recall_failure_is_recoverable(self):
        client = Mock()
        client.recall.return_value = []
        replies = [
            {'choices': [{'message': {'tool_calls': [{'id': 'read-1', 'function': {
                'name': 'mcp__cognee__recall', 'arguments': '{"query":"facts"}'}}]}}]},
            {'choices': [{'message': {'content': 'done'}}]},
            {'choices': [{'message': {'content': '{"memories":[]}'}}]},
        ]
        tool = {'server': 'cognee', 'native_name': 'recall',
                'schema': {'type': 'function', 'function': {'name': 'mcp__cognee__recall'}}}
        with patch.dict(os.environ, ENV, clear=True), \
             patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
             patch('popot_agents.worker.mcp_client.discover_tools',
                   return_value={'mcp__cognee__recall': tool}), \
             patch('popot_agents.worker.mcp_client.call_tool', side_effect=RuntimeError('offline')), \
             patch('popot_agents.worker.model_transport.request.urlopen',
                   side_effect=lambda *a, **kw: io.BytesIO(json.dumps(replies.pop(0)).encode())):
            self.assertEqual(run_session(TASK, ROLE), 'done')

    def test_disabled_optional_memory_does_not_block_the_main_task(self):
        for failure in ('recall', 'start', 'no_project', 'no_credentials'):
            with self.subTest(failure=failure):
                client = Mock()
                client.recall.return_value = []
                if failure == 'recall':
                    client.recall.side_effect = RuntimeError('HTTP 503')
                if failure == 'start':
                    client.session_event.side_effect = RuntimeError('HTTP 503')
                env = dict(ENV)
                if failure == 'no_credentials':
                    env.pop('COGNEE_PASSWORD')
                role = dict(ROLE)
                if failure != 'no_project':
                    role['memory_project'] = 'popot-agents'
                replies = [
                    {'tool_calls': [{'id': str(index), 'function': {
                        'name': 'mcp__cognee__recall', 'arguments': '{"query":"facts"}'}}]}
                    for index in range(RUNTIME['workflow']['max_no_progress'])]
                replies.append({'content': json.dumps({'status': 'completed', 'answer': 'done',
                    'evidence': ['Current service health inspected'], 'remaining_work': [], 'errors': []})})
                calls, state = [], {}
                def respond(request, **kwargs):
                    calls.append(json.loads(request.data))
                    return io.BytesIO(json.dumps({'choices': [{'message': replies.pop(0)}]}).encode())
                tool = {'server': 'cognee', 'native_name': 'recall',
                        'schema': {'type': 'function', 'function': {'name': 'mcp__cognee__recall'}}}
                with patch.dict(os.environ, env, clear=True), \
                     patch('popot_agents.worker.turn_memory.CogneeMemory', return_value=client), \
                     patch('popot_agents.worker.mcp_client.discover_tools',
                           return_value={'mcp__cognee__recall': tool}), \
                     patch('popot_agents.worker.mcp_client.call_tool') as call_tool, \
                     patch('popot_agents.worker.model_transport.request.urlopen', side_effect=respond):
                    self.assertEqual(run_session('Inspect the local services', role, state=state), 'done')
                self.assertEqual(state['outcome']['status'], 'completed')
                self.assertEqual(len(calls), RUNTIME['workflow']['max_no_progress'] + 1)
                call_tool.assert_not_called()
                errors = [json.loads(item['content'])['error'] for item in state['messages']
                          if item['role'] == 'tool']
                self.assertTrue(all('continue' in error.lower() for error in errors))
                if failure != 'no_project':
                    self.assertTrue(all('unavailable' in error for error in errors))
                    self.assertFalse(any('repository URL' in error for error in errors))
                    self.assertIn('dataset_name=popot-agents', calls[0]['messages'][0]['content'])


def test_ax_role_and_observed_failures_reach_project_memory_without_raw_error_logs():
    client = Mock()
    client.recall.return_value = []
    with patch.dict(os.environ, ENV, clear=True):
        memory = TurnMemory({**ROLE, '_ax_role':'designer'}, [{'role':'user','content':'[project: alpha] layout'}],
                            client=client)
        memory.context(10)
        memory.observe('call','render',{},json.dumps({'isError':True,'code':'bad_font','error':'private detail'}))
        memory.observe('guide','read_file',{},'GUIDE.md specifies SVG exports')
        memory.save({'memories': [
            {'kind':'fix','source':'call','text':'bad fix','quote':'bad_font'},
            {'kind':'rule','source':'user','text':'invented','quote':'layout'},
            {'kind':'rule','source':'guide','text':'Export SVG under GUIDE.md','quote':'SVG exports'},
            {'kind':'failure','source':'call','text':'render failed with bad_font','quote':'bad_font'}]})
    assert client.recall.call_args.kwargs['role'] == 'designer'
    assert 'private detail' not in str(memory.summary_messages('blocked'))
    record = json.loads(client.remember.call_args.args[0])
    assert record['agent_role'] == 'designer'
    assert [m['kind'] for m in record['memories']] == ['rule','failure']


def test_nonzero_shell_exit_cannot_be_saved_as_a_fix():
    with patch.dict(os.environ, ENV, clear=True):
        memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        memory.observe('probe', 'bash', {}, 'exit_code=2\nprivate diagnostic details')
        assert memory.save({'memories': [{'kind': 'fix', 'source': 'probe', 'text': 'resolved',
                                         'quote': 'exit_code=2'}]}) == 0
        assert 'private diagnostic' not in str(memory.summary_messages('blocked'))
        assert memory.tools[-1]['status'] == 'error'


def test_memory_save_skips_after_scope_change():
    with patch.dict(os.environ, ENV, clear=True):
        memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
    memory.scope_changed = True
    assert memory.save({'memories': [{'kind': 'fix', 'source': 'user', 'text': 'x', 'quote': 'x'}]}) == 0
    memory.client.remember.assert_not_called()


def test_project_dataset_ignores_empty_repo_and_invalid_role():
    with patch.dict(os.environ, ENV, clear=True):
        assert project_dataset([{'role': 'user', 'content': 'https://github.com/Owner/.git'}]) is None
        for raw_role in (123, 'bad role!'):
            memory = TurnMemory({**ROLE, '_ax_role': raw_role},
                                [{'role': 'user', 'content': TASK}], client=Mock())
            assert memory.role == 'agent'


def test_record_usage_rejects_invalid_values_and_accumulates_valid():
    with patch.dict(os.environ, ENV, clear=True):
        memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        for usage in ({'prompt_tokens': True, 'completion_tokens': -1, 'cost': 'bad'},
                      {'cost': float('inf')},
                      {'cost': -1}, {'cost': 10001}):
            memory.record_usage({'usage': usage})
        assert (memory.tokens_in, memory.tokens_out, memory.cost_usd, memory.cost_reported) == (0, 0, 0, False)
        memory.record_usage({'usage': {'prompt_tokens': 2, 'completion_tokens': 3, 'cost': 1.5}})
        assert (memory.tokens_in, memory.tokens_out, memory.cost_usd, memory.cost_reported) == (2, 3, 1.5, True)


def test_observe_first_action_conditions_and_finish_session_error():
    with patch.dict(os.environ, ENV, clear=True):
        pending = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        pending.observe('call-1', 'read_file', {'path': 'src/app.py'}, '{"executed": false}')
        assert pending.first_action_ms is None
        executed = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        executed.observe('call-2', 'read_file', {'path': 'src/app.py'}, '{"executed": true}')
        assert executed.first_action_ms is not None
        malformed = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=Mock())
        malformed.observe('call-3', 'read_file', {'path': 'src/app.py'}, '[]')
        assert malformed.first_action_ms is not None
        client = Mock()
        client.session_event.side_effect = RuntimeError('session event failed')
        memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
        memory.session_started = True
        memory.finish_session(False)
        client.session_event.assert_called_once()


def test_save_rejects_malformed_and_redacted_items_and_respects_trace_limit():
    with patch.dict(os.environ, ENV, clear=True), patch.dict(MEMORY, {'trace_tool_limit': 1}):
        client = Mock()
        client.remember.return_value = {'status': 'ok'}
        memory = TurnMemory(ROLE, [{'role': 'user', 'content': TASK}], client=client)
        assert memory.save({'memories': 'bad'}) == 0
        assert memory.save({'memories': [None]}) == 0
        memory.evidence['user'] = TASK + ' private-password'
        redacted = [
            {'kind': 'decision', 'source': 'user', 'text': 'private-password', 'quote': 'Review'},
            {'kind': 'decision', 'source': 'user', 'text': 'Review', 'quote': 'private-password'},
        ]
        assert memory.save({'memories': redacted}) == 0
        memory.evidence['user'] = TASK
        memory.tools = [{'name': 'existing', 'status': 'success', 'output_chars': 0}]
        assert memory.save({'memories': [
            {'kind': 'decision', 'source': 'user', 'text': 'Review URL', 'quote': TASK}]}) == 1
        assert len(memory.tools) == 1
