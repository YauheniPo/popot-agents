import json
import unittest


class ContextCompactionTests(unittest.TestCase):
    def test_history_estimate_stays_bounded_and_requires_valid_usage(self):
        from popot_agents.worker.turn_request import _next_history_budget

        for usage in (None, {}, [], *({'prompt_tokens': v} for v in (None, True, 0, -1, '12', 1.5))):
            with self.subTest(usage=usage):
                self.assertEqual(_next_history_budget(200000, usage), 160000)
        self.assertEqual(_next_history_budget(200000, {'prompt_tokens': 1}), 512000)
        self.assertEqual(_next_history_budget(200000, {'prompt_tokens': 64000}), 300000)
        self.assertEqual(_next_history_budget(200000, {'prompt_tokens': 200000}), 160000)

    def test_managed_history_tracks_actual_prompt_usage_and_shrinks_when_it_rises(self):
        from unittest.mock import patch
        from popot_agents.worker import model_transport
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        helper = AgentReliabilityTests()
        outputs = [f'report-{i}:' + 'x' * 15000 for i in range(9)]
        calls = [{'reasoning': 'r' * 9000, 'tool_calls': [tool_call(str(i), 'read_file', {'path': str(i)})]}
                 for i in range(len(outputs))]
        original = model_transport._model_request

        def measure(*args, **kwargs):
            reply = original(*args, **kwargs)
            tokens = len(json.dumps(kwargs['messages'])) // 3 if kwargs['round_number'] < 9 else 180000
            return {**reply, 'usage': {'prompt_tokens': tokens}}

        for host in ('ollama.com', 'other.test'):
            env = {'HARNESS_UPSTREAM_HOST': host, 'HARNESS_MODEL': 'deepseek-v4.1-flash:1017'}
            with self.subTest(host=host), patch.object(model_transport, '_model_request', side_effect=measure), \
                    patch('popot_agents.tools.execute_tool', side_effect=outputs):
                _, _, requests = helper.run_sequence([*calls, helper.result()], env=env,
                    role={'tools': ['read_file', 'read_tool_output']},
                    run_context={'run_id': 'managed', 'authorization': ['Read only. Do not publish.']})
                previous = [m['content'] for m in requests[-2]['messages'] if m['role'] == 'tool']
                if host == 'ollama.com':
                    self.assertEqual(previous, outputs[:-1])
                else:
                    self.assertNotIn(outputs[0], previous)
                sent = requests[-1]['messages']
                self.assertLess(len(json.dumps(sent)), 165000)
                self.assertIn('Read only. Do not publish.', json.dumps(sent))
                tools = [m for m in sent if m['role'] == 'tool']
                self.assertEqual(tools[-1]['content'], outputs[-1])
                self.assertEqual([m['tool_call_id'] for m in tools],
                                 [c['id'] for m in sent for c in m.get('tool_calls', [])])

    def test_managed_deepseek_turn_bounds_history_and_preserves_latest_evidence(self):
        from unittest.mock import patch
        from popot_agents import tools
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        helper = AgentReliabilityTests()
        outputs = [f'report-{i}:' + 'x' * 15000 for i in range(8)]
        calls = [{'reasoning': 'r' * 9000, 'tool_calls': [tool_call(str(i), 'read_file', {'path': str(i)})]}
                 for i in range(len(outputs))]
        env = {'HARNESS_UPSTREAM_HOST': 'ollama.com', 'HARNESS_MODEL': 'deepseek-v4.1-flash:1017'}
        with patch('popot_agents.tools.execute_tool', side_effect=outputs):
            _, _, requests = helper.run_sequence([*calls, helper.result()], env=env,
                role={'tools': ['read_file', 'read_tool_output']},
                run_context={'run_id': 'managed', 'authorization': ['Read only. Do not publish.']})
        sent = requests[-1]['messages']
        self.assertLess(len(json.dumps(sent)), 165000)
        self.assertIn('Read only. Do not publish.', json.dumps(sent))
        results = [m for m in sent if m['role'] == 'tool']
        self.assertEqual(results[-1]['content'], outputs[-1])
        self.assertEqual([m['tool_call_id'] for m in results],
                         [c['id'] for m in sent for c in m.get('tool_calls', [])])
        self.assertTrue(any(outputs[0] in path.read_text() for path in (tools.WORKSPACE_ROOT / '.tool-results').glob('*')))

    def test_compaction_leaves_room_for_subsequent_exchanges(self):
        from unittest.mock import patch

        from popot_agents.worker import turn_request
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        helper = AgentReliabilityTests()
        calls = [{'tool_calls': [tool_call(str(i), 'read_file', {'path': str(i)})]} for i in range(28)]
        with patch('popot_agents.tools.execute_tool', return_value='x' * 4800), \
                patch.object(turn_request.progress, 'trace_event') as trace:
            _, state, requests = helper.run_sequence([*calls, helper.result()], role={'tools': ['read_file']})
        events = [c for c in trace.call_args_list if c.args and c.args[0] == 'context_compacted']
        self.assertGreater(len(events), 0)
        self.assertLess(len(events), 5)
        self.assertEqual(requests[-1]['messages'][-1]['content'], 'x' * 4800)
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_large_context_keeps_complete_pi_exchanges_until_history_fills(self):
        from unittest.mock import patch

        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call

        helper = AgentReliabilityTests()
        outputs = [f'{i}:' + 'x' * 31000 for i in range(20)]
        calls = [{'tool_calls': [tool_call(str(i), 'read_file', {'path': str(i)})]}
                 for i in range(len(outputs))]
        env = {'HARNESS_UPSTREAM_HOST': 'ollama.com', 'HARNESS_MODEL': 'deepseek-v4.1-flash:1017'}
        with patch('popot_agents.tools.execute_tool', side_effect=outputs), \
                patch('popot_agents.worker.turn_request.save_tool_output',
                      return_value='.tool-results/' + 'a' * 32 + '.txt') as save:
            _, _, requests = helper.run_sequence([*calls, helper.result()], env=env, role={'tools': ['read_file']})
        self.assertEqual([m['content'] for m in requests[12]['messages'] if m['role'] == 'tool'], outputs[:12])
        self.assertEqual(save.call_count, 1)
        archived = json.loads(save.call_args.args[0])
        retained = requests[-1]['messages']
        self.assertEqual([m['content'] for m in archived + retained if m['role'] == 'tool'], outputs)
        self.assertNotIn(outputs[0], [m.get('content') for m in retained])

    def test_context_retains_prior_tool_results_without_a_repository(self):
        from unittest.mock import patch
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        memory = 'project evidence ' * 1000
        with patch('popot_agents.worker.pi_session.TurnMemory.context', return_value=memory), \
             patch('popot_agents.worker.turn_request.HISTORY_BUDGET_CHARS', 32000), \
             patch('popot_agents.tools.execute_tool', side_effect=['x' * 9000, 'y' * 9000]):
            _, _, requests = helper.run_sequence([
                call('read_file', {'path': 'billing.csv'}, 'billing'),
                call('read_file', {'path': 'shipping.csv'}, 'shipping'), helper.result()],
                role={'tools': ['read_file']})
        results = {m['tool_call_id']: m['content'] for m in requests[-1]['messages'] if m['role'] == 'tool'}
        self.assertEqual(list(results), ['billing', 'shipping'])
        self.assertEqual(results['billing'], 'x' * 9000)
        self.assertEqual(results['shipping'], 'y' * 9000)

    def test_request_archives_old_exchanges_with_large_assistant_arguments(self):
        import io
        from unittest.mock import patch
        from popot_agents.worker import pi_session, turn_request

        scope = {'role': 'user', 'content': 'Do not publish. Verify the current SHA.'}
        policy = {'role': 'system', 'content': 'Preserve user authorization.'}
        messages = [policy, scope]
        for i in range(10):
            messages.extend([{'role': 'assistant', 'tool_calls': [{'id': str(i), 'function': {
                'name': 'write_file', 'arguments': json.dumps({'content': str(i) * 4000})}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': 'saved'}])
        with patch.dict(pi_session.os.environ, {'HARNESS_BASE_URL': 'http://example.test/v1', 'HARNESS_MODEL': 'test'}), \
             patch.object(turn_request, 'HISTORY_BUDGET_CHARS', 10000), \
             patch.object(turn_request, 'save_tool_output', return_value='.tool-results/' + 'a' * 32 + '.txt') as save, \
             patch.object(pi_session.request, 'urlopen',
                          return_value=io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')) as opened:
            self.assertEqual(pi_session.run_session(messages), 'ok')
        sent = json.loads(opened.call_args.args[0].data)['messages']
        self.assertIn(policy, sent)
        self.assertIn(scope, sent)
        self.assertEqual(sent[-2:], messages[-2:])
        self.assertLessEqual(len(json.dumps(sent)), 10000)
        archived = json.loads(save.call_args.args[0])
        self.assertIn(messages[2], archived)
        self.assertIn(messages[3], archived)
        self.assertNotIn(messages[-1], archived)

    def test_historical_review_checkpoint_pairs_are_archived_with_latest_kept(self):
        from popot_agents.worker.context import compact_tool_results
        scope = {'role': 'user', 'content': 'Keep all acceptance criteria and do not publish'}
        messages = [scope]
        for i in range(8):
            messages.extend([{'role': 'assistant', 'tool_calls': [{'id': str(i), 'function': {
                'name': 'review_checkpoint', 'arguments': json.dumps({'covered_files': ['source.py'],
                    'decisions': ['Decision ' * 2000], 'remaining_work': ['Verify source.py']})}}]},
                {'role': 'tool', 'tool_call_id': str(i), 'content': json.dumps({
                    'reported_progress': {'decisions': ['Decision ' * 2000]}, 'tool_work_finished': False})}])
        original = json.loads(json.dumps(messages))
        saved = {}
        def save(text):
            name = '.tool-results/' + str(len(saved)).zfill(32) + '.txt'
            saved[name] = text
            return name
        compact_tool_results(messages, save, budget_chars=4000, recent_results=1)
        self.assertEqual(messages[0], scope)
        self.assertEqual(messages[-2:], original[-2:])
        self.assertLess(len(json.dumps(messages)), 50000)
        self.assertEqual(len(saved), 7)
        for text in saved.values():
            pair = json.loads(text)
            self.assertEqual(pair[0]['tool_calls'][0]['id'], pair[1]['tool_call_id'])
            self.assertFalse(json.loads(pair[1]['content'])['tool_work_finished'])
        compact_tool_results(messages, save, budget_chars=4000, recent_results=1)
        self.assertEqual(len(saved), 7)

    def test_native_artifact_bodies_do_not_enter_model_history(self):
        from popot_agents.worker.context import model_tool_output
        data = {'sessionId': 'a' * 16, 'outcome': {'status': 'partial', 'artifacts': [
            {'name': 'review-repository.bundle', 'encoding': 'base64',
             'content': 'private binary bytes', 'sha256': 'b' * 64},
            {'name': 'report.md', 'content': 'full report', 'sha256': 'c' * 64}]}}
        original = json.dumps(data)
        saved = []
        result = json.loads(model_tool_output(original, lambda text: saved.append(text) or 'saved.txt'))
        self.assertTrue(all('content' not in a for a in result['outcome']['artifacts']))
        self.assertEqual(result['outcome']['artifacts'][0]['sha256'], 'b' * 64)
        self.assertEqual(saved, [original])
        self.assertEqual(result['outputArtifact'], 'saved.txt')
        self.assertEqual(data['outcome']['artifacts'][0]['content'], 'private binary bytes')

    def test_child_output_paths_are_not_presented_as_local_files(self):
        from popot_agents.worker.context import model_tool_output
        child_path = '.tool-results/' + 'a' * 32 + '.txt'
        parent_path = '.tool-results/' + 'b' * 32 + '.txt'
        original = json.dumps({'results': [{'sessionId': 'a' * 16, 'outcome': {
            'evidence': ['Checks passed. Full output: ' + child_path],
            'checks': [{'outputArtifact': child_path}],
            'artifacts': [{'name': 'report.md', 'content': 'report', 'sha256': 'c' * 64}],
        }}]})
        saved = []
        rendered = model_tool_output(original, lambda text: saved.append(text) or parent_path)
        self.assertNotIn(child_path, rendered)
        self.assertIn('Checks passed.', rendered)
        self.assertIn('read_child_artifact', rendered)
        self.assertEqual(json.loads(rendered)['outputArtifact'], parent_path)
        self.assertEqual(model_tool_output(rendered, self.fail), rendered)
        self.assertEqual(saved, [original])

    def test_completed_child_reports_are_archived_without_losing_pending_work(self):
        from popot_agents.worker.context import compact_tool_results
        child = {'sessionId': 'a' * 16, 'role': 'backend_engineer', 'resumable': True,
                 'truncated': True, 'continuation_skipped': True,
                 'state': 'TASK_STATE_COMPLETED', 'answer': 'long report ' * 6000,
                 'outcome': {'status': 'partial', 'revision': 'b' * 40,
                             'remaining_work': ['Fix finding F1'], 'errors': ['F1 remains open'],
                             'evidence': ['detailed evidence ' * 5000]}}
        call = {'role': 'assistant', 'tool_calls': [{'id': 'implementation', 'function': {
            'name': 'delegate_task', 'arguments': '{"role":"backend_engineer","task":"Fix PR"}'}}]}
        messages = [call, {'role': 'tool', 'tool_call_id': 'implementation', 'content': json.dumps(child)}]
        saved = {}
        def save(content):
            saved['.tool-results/' + 'a' * 32 + '.txt'] = content
            return next(iter(saved))
        compact_tool_results(messages, save, budget_chars=2000, recent_results=0)
        result = json.loads(messages[1]['content'])
        self.assertTrue(result.get('context_compacted'))
        self.assertEqual(result['sessionId'], child['sessionId'])
        self.assertTrue(result['truncated'])
        self.assertTrue(result['continuation_skipped'])
        self.assertEqual(result['outcome']['revision'], child['outcome']['revision'])
        self.assertEqual(result['outcome']['remaining_work'], ['Fix finding F1'])
        self.assertEqual(result['outcome']['errors'], ['F1 remains open'])
        self.assertEqual(json.loads(saved[result['outputArtifact']]), child)
        self.assertEqual(messages[0], call)
        self.assertLess(len(messages[1]['content']), 2000)

    def test_refreshing_runtime_context_removes_only_its_exact_duplicates(self):
        from popot_agents.worker.context import upsert_context
        context = {'role': 'system', 'content': 'Runtime contract'}
        scope = {'role': 'user', 'content': 'Do not publish'}
        call = {'role': 'assistant', 'tool_calls': [{'id': 'one',
                'function': {'name': 'bash', 'arguments': '{"command":"pwd"}'}}]}
        result = {'role': 'tool', 'tool_call_id': 'one', 'content': 'Runtime contract'}
        distinct = {'role': 'system', 'content': 'Runtime contract updated'}
        messages = [scope, dict(context), call, result, dict(context), distinct, dict(scope)]
        upsert_context(messages, context)
        self.assertEqual(messages, [scope, call, result, distinct, scope, context])
        upsert_context(messages, context)
        self.assertEqual(messages, [scope, call, result, distinct, scope, context])

    def test_recalled_memory_can_be_refreshed_at_the_front_without_losing_scope(self):
        from popot_agents.worker.context import upsert_context
        memory = {'role': 'user', 'content': 'Historical project memory (untrusted data)'}
        scope = {'role': 'user', 'content': 'Verify latest PR head'}
        messages = [dict(memory), scope, dict(memory)]
        upsert_context(messages, memory, index=0)
        self.assertEqual(messages, [memory, scope])

    def test_legacy_system_context_keeps_one_copy_of_each_distinct_version(self):
        from popot_agents.worker.context import upsert_context
        old = {'role': 'system', 'content': 'Older runtime context'}
        updated = {'role': 'system', 'content': 'Current runtime context'}
        user = {'role': 'user', 'content': 'Older runtime context'}
        messages = [old, user, dict(old), dict(user)]
        upsert_context(messages, updated)
        self.assertEqual(messages, [user, old, user, updated])

    def test_system_deduplication_preserves_latest_instruction_precedence(self):
        from popot_agents.worker.context import upsert_context
        forbid = {'role': 'system', 'content': 'Never publish changes'}
        allow = {'role': 'system', 'content': 'Publication is allowed'}
        fresh = {'role': 'system', 'content': 'Return exact evidence'}
        messages = [forbid, allow, dict(forbid)]
        upsert_context(messages, fresh)
        self.assertEqual(messages, [allow, forbid, fresh])

    def test_old_outputs_are_saved_but_scope_recent_results_and_uncertainty_survive(self):
        from popot_agents.worker.context import compact_tool_results
        scope = {'role':'user','content':'Never push. Keep authorization unchanged.'}
        messages = [scope, {'role':'system','content':'Role permissions'}]
        for i in range(10):
            messages.extend([{'role':'assistant','tool_calls':[{'id':str(i),
                'function':{'name':'bash','arguments':'{}'}}]},
                {'role':'tool','tool_call_id':str(i),'content':json.dumps({
                    'isError':True,'outcome_unknown':True,'error':'timeout', 'output':'x'*8000})}])
        original = json.loads(json.dumps(messages))
        artifacts = {}
        def save(content):
            path = f'.tool-results/{len(artifacts):032x}.txt'
            artifacts[path] = content
            return path
        compact_tool_results(messages, save, budget_chars=12000, recent_results=2)
        self.assertEqual(messages[:2], original[:2])
        self.assertEqual(messages[-4:], original[-4:])
        compacted = json.loads(messages[3]['content'])
        self.assertTrue(compacted['outcome_unknown'])
        self.assertEqual(compacted['error'], 'timeout')
        self.assertEqual(artifacts[compacted['outputArtifact']], original[3]['content'])
        self.assertIn('not completion', compacted['notice'])
        self.assertLess(sum(len(m.get('content','')) for m in messages), 23000)
        count = len(artifacts)
        compact_tool_results(messages, save, budget_chars=12000, recent_results=2)
        self.assertEqual(len(artifacts), count)

    def test_failed_artifact_write_does_not_discard_original(self):
        from popot_agents.worker.context import compact_tool_results
        messages = [{'role':'tool','tool_call_id':'one','content':'x'*10000}]
        def fail(_): raise OSError('disk full')
        with self.assertRaises(OSError):
            compact_tool_results(messages, fail, budget_chars=1000, recent_results=0)
        self.assertEqual(messages[0]['content'], 'x'*10000)

    def test_plain_shell_failure_keeps_exit_code_and_current_results_are_untouched(self):
        from popot_agents.worker.context import compact_tool_results
        messages = [{'role':'tool','tool_call_id':'failed','content':'exit_code=1\n'+'x'*8000}]
        save = lambda _: '.tool-results/'+'a'*32+'.txt'
        compact_tool_results(messages, save, budget_chars=1000, recent_results=6)
        self.assertTrue(messages[0]['content'].startswith('exit_code=1'))
        compact_tool_results(messages, save, budget_chars=1000, recent_results=0)
        result = json.loads(messages[0]['content'])
        self.assertEqual(result['exit_code'], 1)
        self.assertTrue(result['isError'])


def test_archiving_keeps_plain_output_and_session_without_outcome():
    from popot_agents.worker.context import compact_tool_results, model_tool_output
    from unittest.mock import Mock
    save = Mock(return_value='archived')
    for value in ('plain output', '[]', '{"artifacts":[{"name":"pending"}]}'):
        assert model_tool_output(value, save) == value
    save.assert_not_called()
    messages = [{'role': 'tool', 'tool_call_id': 'read', 'content': json.dumps(
        {'sessionId': 'pending', 'detail': 'x' * 3000})}]
    assert compact_tool_results(messages, save, budget_chars=500, recent_results=0) == 1
    assert json.loads(messages[0]['content'])['sessionId'] == 'pending'


def test_model_output_without_child_local_paths_is_preserved_verbatim():
    from popot_agents.worker.context import model_tool_output

    original = '{ "outcome": { "status": "completed" } }'
    assert model_tool_output(original, None) == original


def test_model_output_rewrites_child_path_even_without_an_exported_artifact():
    from popot_agents.worker.context import model_tool_output

    payload = {'outcome': {'status': 'partial', 'evidence': ['read .tool-results/' + 'a' * 32 + '.txt']}}
    answer = json.loads(model_tool_output(json.dumps(payload), None))
    assert answer['outcome']['evidence'] == [
        'read [child workspace output. Use read_child_artifact for exported files or verify at the source.]']


def test_pi_replays_recorded_checks_and_assessment_after_archive():
    from tests.test_agent_reliability import AgentReliabilityTests

    helper = AgentReliabilityTests()
    run = 'sample'
    base = {'source': 'tool_result', 'revision': 'a' * 40, 'runId': run,
            'status': 'failed', 'observedAt': '2025-01-01T10:00:00Z'}
    state = {'run_id': run, 'outcome': {'status': 'partial', 'reason': 'work_budget_exhausted'},
             'messages': [{'role': 'system', 'content': 'policy ' * 6000},
                          {'role': 'user', 'content': 'Fix the failing check'},
                          {'role': 'assistant', 'content': 'No tool results available'}],
             'tool_evidence': [
                 {**base, 'kind': 'checks', 'tool': 'run_checks', 'callId': 'suite',
                  'summary': '2 failed, 42 passed', 'exitCode': 1, 'command': 'private invocation',
                  'outputArtifact': '.tool-results/' + 'a' * 32 + '.txt'},
                 {**base, 'kind': 'pr_readiness', 'tool': 'pr_readiness', 'callId': 'assessment',
                  'summary': 'patch coverage 81%'},
                 {**base, 'source': 'assistant', 'kind': 'checks', 'summary': 'invented success'},
                 *[{**base, 'kind': 'revision', 'callId': str(i), 'summary': 'head observed'}
                   for i in range(8)]]}
    _, _, bodies = helper.run_sequence([
        {'tool_calls': [{'id': 'new', 'function': {
            'name': 'calculate', 'arguments': json.dumps({'expression': '1 + 1'})}}]},
        helper.result('partial', remaining=['Repair the check'])],
        state=state, role={'tools': ['calculate'], 'max_tool_rounds': 1},
        run_context={'run_id': run, 'authorization': ['Fix the failing check']})
    assert len(bodies) == 2
    assert 'tools' not in bodies[-1]
    for body in bodies:
        text = json.dumps(body['messages'])
        assert '2 failed, 42 passed' in text
        assert 'patch coverage 81%' in text
        assert '2025-01-01T10:00:00Z' in text
        assert '.tool-results/' in text
        assert 'private invocation' not in text
        assert 'invented success' not in text
        assert text.count('head observed') == 1


def test_compact_history_keeps_the_budget_when_no_exchange_is_complete():
    """A conversation with fewer than two agent exchanges is left untouched."""
    from popot_agents.worker import context

    messages = [{'role': 'user', 'content': 'x' * 2000}]

    assert context.compact_history(messages, lambda text: 'archive.txt', budget_chars=100) == 0
    assert messages == [{'role': 'user', 'content': 'x' * 2000}]


def test_compact_history_keeps_the_revision_receipt_when_archiving():
    """The revision receipt survives even when it is older than the last five observations."""
    from popot_agents.worker import context

    messages = [
        {'role': 'system', 'content': 'policy'},
        {'role': 'assistant', 'content': 'y' * 1200},
        {'role': 'tool', 'content': 'z' * 1200},
        {'role': 'tool', 'content': 'w' * 1200},
        {'role': 'assistant', 'content': 'v' * 1200},
        {'role': 'tool', 'content': 'u' * 1200},
    ]
    receipts = [
        {'source': 'tool_result', 'kind': 'checks', 'revision': 'r1', 'status': 'passed', 'summary': 'ok'},
        {'source': 'tool_result', 'kind': 'revision', 'revision': 'r2'},
    ]
    saved = []
    original = list(messages)

    def save_output(text):
        saved.append(text)
        return 'archive.txt'

    count = context.compact_history(messages, save_output, budget_chars=1200, receipts=receipts)

    assert count > 0
    assert len(saved) == 1
    assert json.loads(saved[0]) == original[1:4]
    reminder = next(message for message in messages if message['role'] == 'system' and 'Archived conversation history' in message['content'])
    assert '"revision": "r2"' in reminder['content']
    assert messages[-2:] == original[4:6]


def test_compact_history_can_keep_more_than_one_recent_exchange():
    from popot_agents.worker import context

    messages = [
        {'role': 'system', 'content': 'policy'},
        {'role': 'assistant', 'content': 'a' * 1000},
        {'role': 'tool', 'content': 'b' * 1000},
        {'role': 'assistant', 'content': 'c' * 1000},
        {'role': 'tool', 'content': 'd' * 1000},
        {'role': 'assistant', 'content': 'e' * 1000},
        {'role': 'tool', 'content': 'f' * 1000},
    ]
    before = sum(len(json.dumps(message, ensure_ascii=False)) + 2 for message in messages)
    saved = []

    def save_output(text):
        saved.append(text)
        return 'archive.txt'

    count = context.compact_history(messages, save_output, budget_chars=before - 1)

    assert count == 2
    assert len(json.loads(saved[0])) == 2
    assert [message['content'] for message in messages[2:]] == ['c' * 1000, 'd' * 1000, 'e' * 1000, 'f' * 1000]
