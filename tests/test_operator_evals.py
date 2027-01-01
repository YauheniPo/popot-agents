"""The operator runs the versioned evaluator using its own read-only credential."""
import asyncio
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from popot_agents.artifacts import collect_artifacts


ROOT = Path(__file__).resolve().parents[1]


def observation():
    return {'context': {'span_id': '1' * 16, 'trace_id': '2' * 32},
            'name': 'model', 'span_kind': 'LLM', 'parent_id': None, 'status_code': 'OK',
            'start_time': '2026-11-12T10:00:00+00:00', 'end_time': '2026-11-12T10:00:02+00:00',
            'attributes': {'session.id': 'root', 'popot.root_session_id': 'root',
                           'popot.agent_session_id': 'root', 'popot.role': 'planner',
                           'llm.model_name': 'actual', 'llm.token_count.total': 10,
                           'input.value': 'private task'}, 'events': []}


def phoenix_pages(rows):
    def page(path, **kwargs):
        if path.endswith('/traces'):
            return {'data': [{'trace_id': s['context']['trace_id'], 'spans': [s['context']]}
                             for s in rows], 'next_cursor': None}
        return {'data': rows, 'next_cursor': None}
    return page


class OperatorEvalTests(unittest.TestCase):
    def test_operator_retries_failed_reads_and_fetches_live_phoenix_data_each_time(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        from popot_agents.worker.mcp_client import MCPToolError
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(), {})['summary']}
        args = {'run_id': data['run_id'], 'section': 'by_kind'}
        query = {'query': 'query { __typename }'}
        calls = [{'tool_calls': [tool_call(str(i), 'mcp__evals__read_eval_report', args)]} for i in range(3)]
        calls += [{'tool_calls': [tool_call(str(i), 'mcp__phoenix__executeGraphqlQuery', query)]} for i in (3, 4)]
        actual = []
        self.operator_turn(data, calls, [MCPToolError('read failed'), '{"LLM":{}}', 'old', 'fresh'], actual=actual)
        self.assertEqual(actual, [{'publish': False}, args, args, query, query])

    def test_operator_selects_the_right_rankings_when_switching_back_to_a_large_summary(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        first = build_report(execution(tokens=15411903), {})['summary']
        first['extra'] = 'x' * 48000
        second = build_report(execution(tokens=17915693), {})['summary']
        data = {'run_id': 'a' * 32, 'summary': first}
        calls = [{'tool_calls': [tool_call(key, 'mcp__evals__read_eval_report', {'run_id': key * 32})]}
                 for key in ('b', 'a')]
        actual = []
        answer, _, _ = self.operator_turn(data, calls, [json.dumps(second)], actual=actual)
        self.assertIn('15411903', answer)
        self.assertNotIn('17915693', answer)
        self.assertEqual(len(actual), 2)

    def test_operator_sees_the_failing_tools_without_rereading_the_workflow(self):
        from evals.runtime import build_report
        from tests.test_trace_analysis import execution
        from tests.test_runtime_evals import span
        spans = execution()
        for i, name in enumerate(['bash'] * 5 + ['mcp__evals__run_runtime_evals'] * 4):
            tool = span('TOOL', f'failure-{i}', **{'tool.name': name, 'input.value': 'private command'})
            tool['context']['trace_id'] = 'trace-a'
            tool.update(parent_id=spans[1]['context']['span_id'], status_code='ERROR')
            spans.append(tool)
        summary = build_report(spans, {})['summary']
        answer, _, _ = self.operator_turn({'run_id': 'a' * 32, 'summary': summary})
        self.assertIn('`bash` × 5', answer)
        self.assertIn('`mcp__evals__run_runtime_evals` × 4', answer)
        self.assertNotIn('private command', answer)

    def test_operator_retains_prior_analysis_and_pending_work_after_compaction_only_in_same_workflow(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(), {})['summary']}
        args = {'run_id': data['run_id'], 'section': 'limitations'}
        read = {'tool_calls': [tool_call('read', 'mcp__evals__read_eval_report', args)]}
        _, state, _ = self.operator_turn(data, [read], ['["Scope checked"]'], status='partial',
            answer='Reviewed the historic incidents', remaining=['Check only the missing exit code'])
        calls = [{'tool_calls': [tool_call(str(i), 'mcp__phoenix__executeGraphqlQuery',
                                           {'query': str(i) + 'q' * 18000})]} for i in range(10)]
        for run in ('other', 'diagnostics'):
            _, _, requests = self.operator_turn(None, calls, ['x' * 32000] * len(calls),
                                                state=dict(state), run_id=run)
            for request in requests[-2:]:
                sent = json.dumps(request['messages'])
                for detail in ('Reviewed the historic incidents', 'Check only the missing exit code',
                               'saved_sections', data['run_id']):
                    self.assertEqual(detail in sent, run == 'diagnostics', detail)
                if run == 'diagnostics':
                    self.assertIn('limitations', sent.split('saved_sections')[-1])

    def test_operator_reuses_the_original_large_section_after_resume_and_refreshes_missing_files(self):
        from popot_agents import tools
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(), {})['summary']}
        args = {'run_id': data['run_id'], 'section': 'workflows'}
        read = {'tool_calls': [tool_call('read', 'mcp__evals__read_eval_report', args)]}
        payload = json.dumps([{'details': 'x' * 56000, 'last': 'tail'}])
        _, state, _ = self.operator_turn(data, [read], [payload], status='blocked')
        archive, = (tools.WORKSPACE_ROOT / '.tool-results').glob('*.txt')
        self.assertEqual(archive.read_text(), payload)
        actual = []
        _, _, requests = self.operator_turn(None, [read], [payload], state=dict(state), actual=actual)
        self.assertEqual(actual, [])
        self.assertIn(archive.name, json.dumps(requests[-1]['messages']))
        archive.unlink()
        self.operator_turn(None, [read], [payload], state=dict(state), actual=actual)
        self.assertEqual(actual, [args])

    def test_operator_reuses_included_sections_but_refreshes_publication_and_other_reports(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        data = build_report(execution(), {})
        data['run_id'] = 'a' * 32
        data['provenance']['project'] = 'original'
        args = [{'run_id': data['run_id']}, *[{'run_id': data['run_id'], 'section': name}
                for name in ('summary', 'audit', 'provenance', 'publication', 'publication')],
                {'run_id': 'b' * 32, 'section': 'audit'}]
        calls = [{'tool_calls': [tool_call(str(i), 'mcp__evals__read_eval_report', p)]} for i, p in enumerate(args)]
        actual = []
        _, _, requests = self.operator_turn(data, calls, ['{"published":false}', '{"published":true}',
            '{"invalid_duration":7}'] + ['{}'] * 4, actual=actual)
        self.assertEqual(actual, [{'publish': False}, *args[-3:]])
        outputs = [m['content'] for req in requests[2:-1] for m in req['messages'] if m.get('tool_call_id') == '5']
        self.assertTrue(any('true' in output for output in outputs))

    def test_operator_reads_a_saved_section_only_once_per_report(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(), {})['summary']}
        args = {'run_id': data['run_id'], 'section': 'audit'}
        calls = [{'tool_calls': [tool_call(str(i), 'mcp__evals__read_eval_report', args)]} for i in range(2)]
        _, _, requests = self.operator_turn(data, calls, ['{"invalid_duration":3}', '{"unexpected_refetch":true}'])
        sent = json.dumps(requests[-1]['messages'])
        self.assertIn('invalid_duration', sent)
        self.assertNotIn('unexpected_refetch', sent)

    def test_operator_retains_latest_summary_only_for_the_resumed_workflow(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        from popot_agents.worker import mcp_client
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(tokens=15411903), {})['summary']}
        second = build_report(execution(tokens=17915693), {})['summary']
        read = {'tool_calls': [tool_call('read', 'mcp__evals__read_eval_report', {'run_id': 'b' * 32})]}
        _, state, _ = self.operator_turn(data, [read], [json.dumps(second)], status='blocked')
        helper = AgentReliabilityTests()
        with patch.object(mcp_client, 'discover_tools', return_value={}):
            for run in ('other', 'diagnostics'):
                answer, _, _ = helper.run_sequence([helper.result()], role={'_ax_role': 'project_operator'},
                                                   state=dict(state), run_context={'run_id': run})
                self.assertEqual('17915693' in answer, run == 'diagnostics')
                self.assertNotIn('15411903', answer)

    def test_operator_does_not_replay_stale_or_malformed_rankings(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        data = {'run_id': 'a' * 32, 'summary': build_report(execution(tokens=15411903), {})['summary']}
        again = {'tool_calls': [tool_call('again', 'mcp__evals__run_runtime_evals', {'publish': False})]}
        invalid = build_report(execution(tokens=17915693), {})['summary']
        invalid['workflow_rankings']['tokens']['top'][0]['id'] = 'untrusted text'
        answer, _, _ = self.operator_turn(data, [again], [json.dumps({'run_id': 'b' * 32, 'summary': invalid})])
        self.assertNotIn('15411903', answer)
        self.assertNotIn('untrusted text', answer)

    def test_operator_corrects_missing_rankings_without_retry_or_duplicate(self):
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        spans = execution(tokens=15411903) + execution('trace-b', 'run-b', tokens=17915693, passed=False)
        report = build_report(spans, {})
        data = {'run_id': 'a' * 32, 'summary': report['summary']}
        leader = report['workflows'][-1]['id']
        draft = 'Largest workflow consumed 15411903 tokens.'
        answer, state, requests = self.operator_turn(data, answer=draft)
        self.assertIn(leader, answer)
        self.assertIn('17915693', answer)
        self.assertIn('Ложное завершение', answer)
        self.assertIn('Стоимость, USD — нет полных данных', answer)
        self.assertIn(draft, answer)
        self.assertEqual(len(requests), 2)
        self.assertEqual(state['outcome']['status'], 'completed')
        self.assertEqual(self.operator_turn(data, answer=answer)[0], answer)

    def test_operator_keeps_rankings_in_work_and_final_requests_after_archiving(self):
        from tests.test_harness_loops import tool_call
        from tests.test_trace_analysis import execution
        from evals.runtime import build_report
        report = build_report(execution(tokens=15411903) + execution('trace-b', 'run-b', tokens=17915693), {})
        data = {'run_id': 'a' * 32, 'summary': report['summary'], 'private': 'temporary observation'}
        name = 'mcp__phoenix__executeGraphqlQuery'
        calls = [{'tool_calls': [tool_call(str(i), name, {'query': str(i) + 'q' * 18000})]} for i in range(10)]
        _, _, requests = self.operator_turn(data, calls, ['x' * 32000] * len(calls))
        self.assertEqual(requests[-1]['tool_choice'], 'none')
        for request in requests[-2:]:
            sent = json.dumps(request['messages'])
            self.assertNotIn('temporary observation', sent)
            self.assertIn('17915693', sent)
            self.assertIn('15411903', sent)
            self.assertIn(data['run_id'], sent)

    def operator_turn(self, data, calls=(), pages=(), *, answer='Analysis done', status='completed', actual=None,
                      state=None, run_id='diagnostics', remaining=None):
        from popot_agents.tools import preserve_tool_output
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_harness_loops import tool_call
        from popot_agents.worker import mcp_client
        helper = AgentReliabilityTests()
        name = 'mcp__evals__run_runtime_evals'
        start = {'tool_calls': [tool_call('start', name, {'publish': False})]}
        schemas = {key: {'server': key.split('__')[1], 'native_name': key.split('__')[2],
                   'schema': {'type': 'function', 'function': {'name': key, 'parameters': {'type': 'object'}}}}
                   for key in (name, 'mcp__evals__read_eval_report', 'mcp__phoenix__executeGraphqlQuery')}
        replies = [start, *calls] if data is not None else list(calls)
        results = iter([json.dumps(data), *pages] if data is not None else pages)
        def respond(config, native, params, *, timeout_seconds, on_result=None):
            if actual is not None:
                actual.append(params)
            output = next(results)
            if isinstance(output, Exception):
                raise output
            if on_result:
                on_result(params, output)
            return preserve_tool_output(output)
        role = {'_ax_role': 'project_operator', 'tools': [], 'max_tool_rounds': len(replies),
                'mcpServers': {'evals': {}, 'phoenix': {}}}
        with patch.object(mcp_client, 'discover_tools', return_value=schemas), \
                patch.object(mcp_client, 'call_tool', side_effect=respond):
            return helper.run_sequence([*replies, helper.result(status=status, answer=answer, remaining=remaining)], role=role,
                                       run_context={'run_id': run_id}, state=state)

    def test_operator_reports_all_affected_counts_and_ranks_only_complete_prices(self):
        from evals.operator_tools import RuntimeEvals
        from tests.test_trace_analysis import execution
        spans = []
        for i in range(5):
            root, agent, model = execution(f'trace-{i}', f'run-{i}', passed=False)
            if i < 4:
                model['attributes']['llm.cost.total'] = i / 10
            if i == 3:
                model['attributes']['baseline.gateway_attempts'] = 2
            root['end_time'] = f'2026-11-12T10:00:0{i+3}+00:00'
            model['status_code'] = 'ERROR'
            spans.extend([root, agent, model])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = phoenix_pages(spans)
            runner = RuntimeEvals(tmp)
            result = runner.run(end='2026-11-12T11:00:00Z', publish=False)
            rankings = runner.read(result['run_id'])['workflow_rankings']
            self.assertEqual([x['value'] for x in rankings['cost_usd']['top']], [.2, .1, 0.])
            self.assertEqual(rankings['latency_seconds']['top'][0]['value'], 7)
            self.assertEqual(rankings['request_errors']['count'], 5)
            self.assertEqual(rankings['false_completion']['count'], 5)
            self.assertEqual(len(rankings['false_completion']['top']), 3)
            self.assertEqual(rankings['tokens']['count'], 4)
            self.assertNotIn('tool_errors', rankings)

    def test_operator_ranks_the_larger_workflow_even_when_it_is_last(self):
        from evals.operator_tools import RuntimeEvals
        from tests.test_trace_analysis import execution
        spans = execution(tokens=15411903) + execution('trace-b', 'run-b', tokens=17915693)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = phoenix_pages(spans)
            runner = RuntimeEvals(tmp)
            result = runner.run(end='2026-11-12T11:00:00Z', publish=False)
            rows = runner.read(result['run_id'], 'workflows')
            self.assertEqual(rows[-1]['metrics']['total_tokens'], 17915693)
            top = result['summary']['workflow_rankings']['tokens']['top']
            self.assertEqual(top, [{'id': rows[-1]['id'], 'value': 17915693},
                                   {'id': rows[0]['id'], 'value': 15411903}])

    def test_baseline_report_symlink_cannot_escape_the_workspace(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.return_value = {'data': [], 'next_cursor': None}
            runner = RuntimeEvals(tmp)
            directory = runner.directory('a' * 32)
            directory.mkdir(parents=True)
            private = Path(outside) / 'private.json'
            private.write_text('{}')
            (directory / 'report.json').symlink_to(private)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                runner.run(baseline_run_id='a' * 32, publish=False)

    def test_operator_exposes_workflow_evidence_from_original_payloads(self):
        from evals.operator_tools import RuntimeEvals
        from tests.test_trace_analysis import execution
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = phoenix_pages(execution())
            runner = RuntimeEvals(tmp)
            result = runner.run(end='2026-11-12T11:00:00Z', publish=False)
            rows = runner.read(result['run_id'], 'workflows')
            self.assertEqual(rows[0]['quality'], 1)
            snapshot = runner.directory(result['run_id']) / 'snapshot.json'
            self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
            self.assertIn('input.value', snapshot.read_text())

    def test_runner_reads_phoenix_with_role_key_and_exports_real_report_artifacts(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'viewer-value',
                                          'PHOENIX_ADMIN_SECRET': 'admin-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api_type:
            api_type.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            result = runner.run(hours=12, end='2026-11-12T11:00:00Z', publish=False)
            self.assertEqual(result['summary']['spans'], 1)
            self.assertEqual(result['summary']['tokens'], 10)
            self.assertFalse(result['published'])
            self.assertEqual(api_type.call_args.args[1], 'viewer-value')
            api = api_type.return_value
            self.assertTrue(api.call.call_args_list)
            self.assertTrue(all('payload' not in call.kwargs for call in api.call.call_args_list))
            report = runner.read(result['run_id'], 'summary')
            self.assertEqual(report['llm_calls'], 1)
            artifacts = collect_artifacts(tmp)
            self.assertEqual({a['name'] for a in artifacts},
                             {'runtime-evals-report.json.gz', 'runtime-evals-summary.md'})
            report_bytes = (Path(tmp) / 'artifacts/runtime-evals-report.json.gz').read_bytes()
            exported = json.loads(gzip.decompress(report_bytes))
            self.assertEqual(exported['summary'], result['summary'])
            self.assertNotIn('private task', json.dumps(exported))
            self.assertNotIn('viewer-value', json.dumps(exported))
            self.assertNotIn('admin-value', json.dumps(exported))

    def test_operator_separates_requested_usage_from_session_history(self):
        from evals.operator_tools import RuntimeEvals
        inside, before, after = observation(), observation(), observation()
        before['context']['span_id'] = '3' * 16
        before['start_time'] = '2026-11-12T09:59:59Z'
        after['context']['span_id'] = '4' * 16
        after['start_time'] = '2026-11-12T11:00:00Z'
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'fixture-key'}), \
                patch('evals.operator_tools.BoundedAPI') as api:
            api.return_value.call.side_effect = [
                {'data': {'id': 'project'}}, {'data': [inside], 'next_cursor': None},
                {'data': [{'trace_id': inside['context']['trace_id'],
                           'spans': [s['context'] for s in (inside, before, after)]}], 'next_cursor': None},
                {'data': [before, after], 'next_cursor': None}]
            runner = RuntimeEvals(tmp)
            result = runner.run(hours=1, end='2026-11-12T11:00:00Z', publish=False)
            self.assertEqual(result['summary']['tokens'], 30)
            self.assertEqual(result['summary']['window']['tokens'], 10)
            self.assertEqual(result['summary']['window']['spans'], 1)
            self.assertEqual(runner.read(result['run_id']), result['summary'])

    def test_publish_uses_the_same_role_key_and_returns_a_write_receipt(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', return_value=9) as annotate:
            api.return_value.call.side_effect = phoenix_pages([observation()])
            result = RuntimeEvals(tmp).run()
            self.assertTrue(result['published'])
            self.assertEqual(result['annotations'], 9)
            self.assertEqual(api.call_args.args[1], 'member-value')
            self.assertIs(annotate.call_args.args[0], api.return_value)

    def test_missing_role_key_never_falls_back_to_admin(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_ADMIN_SECRET': 'admin-only'}, clear=True), \
                patch('evals.operator_tools.BoundedAPI') as api:
            runner = RuntimeEvals(tmp)
            with self.assertRaisesRegex(ValueError, 'PHOENIX_API_KEY'):
                runner.run()
            api.assert_not_called()

    def test_failed_publish_returns_saved_run_and_unknown_write_count(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', side_effect=RuntimeError('Phoenix HTTP 503')):
            api.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            result = runner.run()
            self.assertFalse(result['published'])
            self.assertEqual(result['status'], 'failed_or_unknown')
            self.assertIsNone(result['annotations'])
            self.assertEqual(runner.read(result['run_id'], 'summary')['spans'], 1)

    def test_repeated_fixed_window_reuses_the_confirmed_run(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict('os.environ', {'PHOENIX_API_KEY': 'member-value'}), \
                patch('evals.operator_tools.BoundedAPI') as api, \
                patch('evals.operator_tools.annotate', return_value=9) as annotate:
            api.return_value.call.side_effect = phoenix_pages([observation()])
            runner = RuntimeEvals(tmp)
            first = runner.run(end='2026-11-12T11:00:00Z')
            read_count = api.return_value.call.call_count
            second = runner.run(end='2026-11-12T11:00:00Z')
            self.assertEqual(first['run_id'], second['run_id'])
            self.assertTrue(second['reused'])
            self.assertEqual(annotate.call_count, 1)
            self.assertEqual(api.return_value.call.call_count, read_count)
            (runner.directory(first['run_id']) / 'publication.json').unlink()
            recovered = runner.run(end='2026-11-12T11:00:00Z')
            self.assertTrue(recovered['published'])
            self.assertTrue(recovered['reused'])
            self.assertEqual(annotate.call_count, 2)
            self.assertEqual(api.return_value.call.call_count, read_count)

    def test_bad_windows_and_report_paths_fail_before_access(self):
        from evals.operator_tools import RuntimeEvals
        with tempfile.TemporaryDirectory() as tmp, patch('evals.operator_tools.BoundedAPI') as api:
            runner = RuntimeEvals(tmp)
            for hours in (True, 0, -1, 169, float('nan'), float('inf')):
                with self.subTest(hours=hours), self.assertRaises(ValueError):
                    runner.run(hours=hours)
            for run_id in ('../.env', '/reports/example.json', 'not-a-run'):
                with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                    runner.read(run_id, 'summary')
            with self.assertRaises(ValueError):
                runner.read('a' * 32, '../snapshot.json')
            api.assert_not_called()

    def test_capture_budget_stops_without_returning_a_partial_success(self):
        from evals.operator_tools import BoundedAPI
        api = BoundedAPI('http://localhost:6006', 'viewer', max_spans=1)
        with patch('evals.runtime.API.call', return_value={'data': [observation()], 'next_cursor': 'next'}):
            api.call('/spans')
            with self.assertRaisesRegex(ValueError, 'limit'):
                api.call('/spans')
        with patch('evals.operator_tools.time.monotonic', return_value=api.deadline + 1), \
                patch('evals.runtime.API.call') as underlying:
            with self.assertRaisesRegex(TimeoutError, 'deadline'):
                api.call('/spans')
            underlying.assert_not_called()

    def test_operator_retries_only_the_failed_get_once_within_its_deadline(self):
        import io
        from urllib.error import URLError
        from evals.operator_tools import BoundedAPI
        api = BoundedAPI('http://localhost:6006', 'viewer')
        fault = URLError('connection interrupted')
        good = io.BytesIO(b'{"data":[],"next_cursor":null}')
        with patch.object(api.opener, 'open', side_effect=[fault, good]) as request:
            page = api.call('/spans', params={'cursor': 'continue'})
            self.assertEqual(page['data'], [])
            first, retry = request.call_args_list
            self.assertEqual(first.args[0].full_url, retry.args[0].full_url)
        with patch.object(api.opener, 'open', side_effect=fault) as request:
            with self.assertRaisesRegex(RuntimeError, 'Phoenix connection failed'):
                api.call('/spans')
            self.assertEqual(request.call_count, 2)
            request.reset_mock()
            with self.assertRaisesRegex(RuntimeError, 'Phoenix connection failed'):
                api.call('/span_annotations', payload={'data': []})
            request.assert_called_once()
        with patch.object(api.opener, 'open', side_effect=fault) as request, \
                patch('evals.operator_tools.time.monotonic', side_effect=[api.deadline - 1, api.deadline]):
            with self.assertRaisesRegex(TimeoutError, 'deadline'):
                api.call('/spans')
            request.assert_called_once()

    def test_operator_retains_evidence_without_counting_llm_prompts_twice(self):
        from evals.operator_tools import BoundedAPI
        from evals.runtime import build_report
        from tests.test_trace_analysis import execution
        spans = execution()
        llm = next(s for s in spans if s['span_kind'] == 'LLM')
        llm['attributes']['input.value'] = 'private' * 30000
        llm['attributes']['llm.input_messages.0.message.content'] = llm['attributes']['input.value']
        api = BoundedAPI('http://localhost:6006', 'viewer', max_bytes=16000)
        with patch('evals.runtime.API.call', return_value={'data': spans, 'next_cursor': None}):
            captured = api.call('/v1/projects/test/spans')['data']
        self.assertNotIn('private', json.dumps(captured))
        provenance = {'snapshot_mode': 'llm_input_sha256'}
        self.assertEqual(build_report(captured, provenance)['workflows'], build_report(spans, {})['workflows'])
        self.assertFalse(build_report(captured, {})['workflows'][0]['telemetry_complete'])
        captured[-1]['attributes']['popot.input.truncated'] = True
        self.assertFalse(build_report(captured, provenance)['workflows'][0]['telemetry_complete'])
        self.assertEqual(api.seen, len(spans))
        self.assertLess(api.bytes_seen, api.max_bytes)

    def test_mcp_explains_capture_limit_and_hides_unexpected_exception_details(self):
        from mcp.server.mcpserver.exceptions import ToolError
        from evals.operator_tools import create_server, BoundedAPI
        server = create_server()
        api = BoundedAPI('http://localhost:6006', 'viewer', max_bytes=1)
        with patch('evals.runtime.API.call', return_value={'data': [observation()]}), \
                patch('evals.operator_tools.RuntimeEvals.run', side_effect=lambda *a: api.call('/spans')):
            request = server.call_tool('run_runtime_evals', {'hours': 24, 'publish': False})
            with self.assertRaisesRegex(ToolError, 'payload limit.*narrow'):
                asyncio.run(request)
        with patch('evals.operator_tools.RuntimeEvals.run', side_effect=RuntimeError('sensitive')):
            request = server.call_tool('run_runtime_evals', {'publish': False})
            with self.assertRaises(ToolError) as caught:
                asyncio.run(request)
            self.assertNotIn('sensitive', str(caught.exception))

    def operator_instructions(self, role):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call
        helper = AgentReliabilityTests()
        _, _, bodies = helper.run_sequence([call('read_skill', {'name': 'operations/runtime-evals'}), helper.result()],
                                          role={**role, 'mcpServers': {}})
        return '\n'.join(m['content'] for m in bodies[-1]['messages'] if m.get('content'))

    def test_only_operator_loads_eval_tools_and_can_read_the_runbook(self):
        from popot_agents.skills import prepare_role_config
        roles = {p.stem: json.loads(p.read_text()) for p in (ROOT / 'config/roles').glob('*.json')}
        operator = roles['project_operator']
        self.assertEqual(operator['mcpServers']['evals'], {
            'optional': True,
            'command': ['python', '/app/evals/operator_tools.py'],
            'tools': ['run_runtime_evals', 'read_eval_report']})
        self.assertEqual({name for name, role in roles.items() if 'evals' in role.get('mcpServers', {})},
                         {'project_operator'})
        self.assertNotIn('PHOENIX_ADMIN_SECRET', operator['env_names'])
        self.assertIn('bash', operator['tools'])
        self.assertEqual(operator['permissions']['workspace'], 'temporary')
        self.assertFalse({'read_file', 'write_file', 'run_checks'} & set(operator['tools']))
        prepared = prepare_role_config(operator)
        self.assertIn('operations/runtime-evals', prepared['instructions'])
        self.assertNotIn('popot_eval_comparison', prepared['instructions'])
        instructions = self.operator_instructions(operator)
        for text in ('run_runtime_evals', 'read_eval_report', 'functional_success',
                     'cases.json', 'VIEWER', '64', 'PHOENIX_API_KEY', 'publish=false',
                     'uncovered period', 'continue independent diagnostics'):
            self.assertIn(text, instructions)

    def test_operator_can_locate_dashboards_and_query_comparable_metric_evidence(self):
        operator = json.loads((ROOT / 'config/roles/project_operator.json').read_text())
        instructions = self.operator_instructions(operator)
        for text in ('http://127.0.0.1:3002/d/popot-evals', 'kind=metrics',
                     'popot_eval_info', 'popot_eval_progress', 'popot_eval_comparison',
                     'popot_eval_value', 'popot_eval_improvement', 'last_over_time',
                     'series', 'baseline', 'baseline − experiment', 'experiment − baseline',
                     'judge_fingerprint', 'self_score', 'display_name', 'Phoenix experiment number'):
            with self.subTest(text=text):
                self.assertIn(text, instructions)

    def test_operator_guidance_covers_current_comparison_limits(self):
        operator = json.loads((ROOT / 'config/roles/project_operator.json').read_text())
        instructions = self.operator_instructions(operator)
        for tool in operator['mcpServers']['evals']['tools']:
            self.assertIn('mcp__evals__' + tool, instructions)
        for text in ('compare different dates', 'same cases and repetitions',
                     'different matrix runs', 'judge_score', 'other independently measured metrics',
                     'MCP discovery', 'independent judge', 'telemetry_verification',
                     'Phoenix experiments and saved reports', 'separate retention',
                     'Качество результата', 'Ошибки и повторы'):
            with self.subTest(text=text):
                self.assertIn(text, instructions, 'Runbook must cover: ' + text)

    def test_worker_packages_evaluator_and_local_mcp_entrypoint(self):
        dockerfile = (ROOT / 'ax_local/docker/worker.Dockerfile').read_text()
        ignored = (ROOT / 'ax_local/docker/worker.Dockerfile.dockerignore').read_text()
        for path in ('evals/__init__.py', 'evals/runtime.py', 'evals/metrics.py', 'evals/operator_tools.py', 'evals/config.json'):
            self.assertIn(path, dockerfile)
            self.assertIn('!' + path, ignored)

    def test_deployment_manages_only_the_configured_operator_membership(self):
        from evals.phoenix_providers import provision_operator
        api = Mock()
        viewer = {'id': 'operator', 'email': 'operator@example.com', 'role': {'name': 'VIEWER'}}
        member = {**viewer, 'role': {'name': 'MEMBER'}}
        page = lambda user: {'users': {'edges': [{'node': user}],
                                     'pageInfo': {'hasNextPage': False, 'endCursor': None}}}
        api.query.side_effect = [page(viewer), {'patchUser': {'user': member}}, page(member)]
        result = provision_operator({'email': viewer['email'], 'role': 'MEMBER'}, api)
        self.assertEqual(result['role'], 'MEMBER')
        mutation = api.query.call_args_list[1]
        self.assertEqual(mutation.args[1], {'input': {'userId': 'operator', 'newRole': 'MEMBER'}})
        api.reset_mock()
        api.query.side_effect = [page(member)]
        self.assertEqual(provision_operator({'email': viewer['email'], 'role': 'MEMBER'}, api)['role'], 'MEMBER')
        self.assertEqual(api.query.call_count, 1)


if __name__ == '__main__':
    unittest.main()
